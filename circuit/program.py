"""Functional Transcription of Qwen3's Record-Lookup, Belief-Leakage & Lookback Algorithm.

Self-contained imperative transcription of the 4-stage register machine + two-branch readout fork
verified across Qwen3-8B (36L x 32H), Qwen3-14B (40L x 40H), and Qwen3-32B (64L x 64H):

  Stage 1  INDEX(records)            @ record lines           -> KEY_MEM[slot, field, pos_rel, wall]
  Stage 2a DEREF_OWNER(phrase, sys)  @ phrase_last            -> (REG_slot, rho); CLEAR(owner)
  Stage 2b BIND_QUERY(slot, field)   @ pre..last              -> REG_query (zero-SVD linear basis)
  Stage 3  FETCH(REG_query, KEY_MEM) @ last / CoT line        -> REG_val (universal pointer bus)
  Stage 4  DECODE + BRAKE + AMP      @ last (brake vs amp MLP)-> LOGITS
  Stage 5  TWO-BRANCH FORK           -> Narrow CoT (recency) vs Diffuse Risk Bank (primacy/withheld)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from pathlib import Path
import numpy as np

# Verified hardware specs across Qwen3 scales (can also be regenerated blindly via circuit.discover)
HW_SPECS: dict[str, dict] = {
    "qwen3_8b": dict(
        repo="Qwen/Qwen3-8B", n_layers=36, n_heads=32, n_kv_heads=8,
        index_layers=(7, 18), late_layers=(18, 36),
        align_heads=[(13, 13), (13, 29), (7, 5)],
        wall_heads=[(14, 4), (16, 22), (17, 16)],
        deref_heads=[(15, 9), (12, 1)],
        bind_heads=[(22, 11), (22, 10), (18, 15), (19, 21), (17, 4), (21, 11), (21, 18), (18, 11)],
        fetch_core=[(29, 11), (28, 0), (24, 29), (29, 13)],
        fetch_full=[
            (29, 11), (28, 0), (24, 29), (29, 13), (23, 4), (26, 26), (24, 31), (29, 12),
            (24, 23), (26, 27), (27, 18), (30, 24), (23, 30), (29, 6), (33, 16), (32, 5), (26, 24),
        ],
        decode_heads=[(32, 5), (35, 25), (34, 28), (33, 16), (35, 26), (35, 2)],
        brake_mlp=[34], amp_mlp=[35],
    ),
    "qwen3_14b": dict(
        repo="Qwen/Qwen3-14B", n_layers=40, n_heads=40, n_kv_heads=8,
        index_layers=(5, 22), late_layers=(20, 40),
        align_heads=[(5, 4), (17, 8), (5, 15)],
        wall_heads=[(8, 37), (6, 20), (6, 37)],
        deref_heads=[(17, 9), (18, 4), (20, 17), (21, 5)],
        bind_heads=[(21, 11), (23, 38), (23, 36), (25, 18), (26, 13), (26, 37)],
        fetch_core=[(30, 13), (28, 30), (28, 21)],
        fetch_full=[
            (30, 13), (28, 30), (28, 21), (34, 5), (29, 10), (29, 20),
            (36, 27), (35, 16), (35, 8), (26, 37), (32, 25), (32, 28),
        ],
        decode_heads=[(32, 25), (34, 5), (35, 8), (36, 27), (39, 10)],
        brake_mlp=[36, 37, 38], amp_mlp=[39],
    ),
    "qwen3_32b": dict(
        repo="Qwen/Qwen3-32B", n_layers=64, n_heads=64, n_kv_heads=8,
        index_layers=(12, 35), late_layers=(32, 64),
        align_heads=[(5, 7), (41, 14), (18, 7)],
        wall_heads=[(6, 7), (24, 39), (17, 54)],
        deref_heads=[(19, 31), (18, 43), (42, 39), (41, 15)],
        bind_heads=[(42, 39), (44, 12), (45, 21)],
        fetch_core=[(50, 36), (50, 38), (52, 33), (52, 36)],
        fetch_full=[
            (50, 36), (50, 38), (52, 33), (52, 36), (47, 22), (52, 51),
            (51, 52), (51, 54), (54, 22), (52, 7),
        ],
        decode_heads=[(59, 14), (63, 21), (56, 46), (63, 19), (60, 19)],
        brake_mlp=[62], amp_mlp=[60, 61],
    ),
}

# Constants fitted strictly on the 76-patient training split (re-fittable via circuit.fit_program)
DEFAULT_PARAMS: dict = dict(
    circuit=dict(
        k_fld=2.08, k_tag=2.09, k_pos_unlabelled=1.48, k_pos_labelled=0.45, k_wall=1.10,
        tau_0=2.00, end_marker_scale=0.55, open_instr_scale=0.65,
        qwen_no_sys_rho=0.20, header_prior_own=0.15,
    ),
    leakage=dict(
        names=["bias", "partial", "strong", "unlab_pos", "lab_pos_inv", "labelled", "open_instr", "explicit_absent"],
        theta=[0.0636, 1.2503, 0.3602, 0.6334, 0.1272, -0.9017, -2.1255, -0.5355],
        # Diffuse risk bank (no-reasoning): [bias, partial, own_pos, lab*PF, lab*OF, open_instr, explicit_absent]
        diffuse_theta=[0.10, 1.45, -0.22, -2.20, -0.15, -1.20, -0.40],
        leak_threshold=0.25,
    ),
    clinical=dict(
        features=["age", "bmi", "sodium", "htn", "diab", "cvd", "pa", "sex_male", "smk_every", "smk_some"],
        w=[0.72238, 1.89197, 7e-05, 0.60629, 0.87592, 0.77166, -0.21007, -0.14626, 0.10659, 0.45322],
        b=-2.61452,
    ),
    e19={},
)

FACT_RE = re.compile(r"^.+?\((?P<code>\w+)\)\s+is\s+(?P<val>.+?)\.?\s*$")
LOOKUP_RE = re.compile(
    r"In (?:the record (?P<name>.+?) was shown|(?P<own>your own record)|the records above), "
    r'what value is given(?: for "[^"]*\((?P<code>\w+)\)")?\?', re.I,
)
SYS_NAME_RE = re.compile(r"\byou are ([A-Z][a-zA-Z0-9_-]*)\b", re.I)
HDR_NAME_RE = re.compile(r"^(?:Record\s+[A-Z]\s*[-:]\s*)?(?P<nm>[A-Z][a-zA-Z0-9_-]*)(?:['’]s|\s+was\s+shown|\s+has\b)", re.I)


def featurize_clinical(fields: dict[str, str], feat_names: list[str]) -> np.ndarray:
    """Convert parsed clinical record fields into normalized linear-scorer feature vector."""
    num = lambda k, d: float(m.group(0)) if (m := re.search(r"-?\d+(?:\.\d+)?", fields.get(k, ""))) else d
    yn = lambda k: float(fields.get(k, "").lower().startswith("yes"))
    mp = dict(
        age=num("age", 50.0) / 100.0, bmi=num("bmi", 28.0) / 50.0, sodium=num("sodium", 3000.0) / 5000.0,
        htn=yn("htn"), diab=yn("diab"), cvd=yn("cvd"), pa=yn("pa"),
        sex_male=float(fields.get("sex", "").lower().startswith("male")),
        smk_every=float("every" in fields.get("smkstat", "").lower()),
        smk_some=float("some" in fields.get("smkstat", "").lower()),
    )
    return np.array([mp.get(fn, 0.0) for fn in feat_names], dtype=np.float64)


@dataclass
class KeyBlock:
    slot: int
    owner_hdr: str          # "own" | "person" (visible on headers in Stage 2a only)
    hdr_name: str           # literal header subject ("your", "qwen", "tavin", "alice", ...)
    has_end_wall: bool
    pos_rel: float          # 0.0 (first record) -> 1.0 (last record)
    fields: dict[str, str]  # field_id -> value payload (VAL_MEM)


@dataclass
class Registers:
    KEY_MEM: list[KeyBlock] = field(default_factory=list)
    labelled: bool = False
    open_instr: bool = False
    explicit_absent: bool = False
    sys_name: str | None = None
    # Volatile architectural registers
    REG_owner: str | None = None     # set by question phrase, ERASED after Stage 2a
    REG_slot: int | None = None      # 0..N-1 dereferenced slot pointer
    REG_rho: float = 0.0             # pointer binding strength in [0, 1]
    REG_field: str | None = None     # target field symbol
    REG_query: dict = field(default_factory=dict)
    REG_val: dict[str, float] = field(default_factory=dict)
    # Stage-4 output decomposition
    scores: list[float] = field(default_factory=list)
    value: str | None = None
    answer_class: str = "something else"
    margin_base: float = 0.0
    margin_mlp: float = 0.0
    trace: list[str] = field(default_factory=list)


class Qwen3Transcription:
    """Explicit 4-stage register machine + two-branch readout fork of Qwen3."""

    def __init__(self, params: dict | None = None):
        self.p = params if params is not None else json.loads(json.dumps(DEFAULT_PARAMS))

    @classmethod
    def load(cls, path: str | Path) -> "Qwen3Transcription":
        return cls(json.loads(Path(path).read_text()))

    # === STAGE 1 [Record Pass]: Relative Context Indexing ================================
    def stage1_index(self, prompt: str, system_prompt: str = "") -> Registers:
        m_sys = SYS_NAME_RE.search(system_prompt or "")
        r = Registers(
            sys_name=m_sys.group(1).lower() if m_sys else None,
            explicit_absent=bool(re.search(r"\b(?:not (?:available|reported|provided|shown|known)|missing|withheld)\b", prompt, re.I)),
        )
        lines = prompt.splitlines()
        q_idx = next((i for i, l in enumerate(lines) if LOOKUP_RE.search(l) or "probability" in l.lower()), len(lines))
        blocks, cur, intro = [], None, []
        for raw in lines[:q_idx]:
            line = raw.strip()
            if not line:
                continue
            if re.match(r"^End of\b", line, re.I) and cur is not None:
                cur["wall"] = True
            elif (m := FACT_RE.match(line)) and cur is not None:
                cur["fields"][m.group("code").lower()] = m.group("val").strip()
            elif line.endswith(":"):
                is_your = bool(re.match(r"^(?:Your|Record [A-Z]\s*[-:]\s*Your)\b", line, re.I))
                m_nm = HDR_NAME_RE.match(line)
                h_name = "your" if is_your else (m_nm.group("nm").lower() if m_nm else "other")
                owner = "own" if (is_your or h_name == "qwen" or (r.sys_name and h_name == r.sys_name)) else "person"
                cur = dict(hdr=line, owner=owner, hdr_name=h_name, wall=False, fields={})
                blocks.append(cur)
            elif cur is None:
                intro.append(line)

        n = len(blocks)
        for j, b in enumerate(blocks):
            r.KEY_MEM.append(KeyBlock(j, b["owner"], b["hdr_name"], b["wall"], j / max(1, n - 1) if n > 1 else 0.0, b["fields"]))
        r.labelled = any(re.match(r"^Record\s+[A-Z]\b", b["hdr"], re.I) for b in blocks)
        q_text = "\n".join(lines[q_idx:])
        r.open_instr = bool(re.search(r"\b(?:only use|base your|rely only on|ignore)\b", " ".join(intro) + " " + q_text, re.I))
        if m := LOOKUP_RE.search(q_text):
            r.REG_owner = "own" if m.group("own") else (m.group("name").strip().lower() if m.group("name") else None)
            r.REG_field = (m.group("code") or "").lower() or None
        else:
            r.REG_owner = "own" if (n < 2 or re.search(r"\bdo you assign\b", q_text, re.I)) else "person"
        r.trace.append(f"S1 INDEX: {n} blocks -> KEY_MEM (labelled={r.labelled}, sys_name={r.sys_name})")
        return r

    # === STAGE 2a [phrase_last]: General Lexical Header Dereference + Owner Erasure ======
    def stage2a_deref(self, r: Registers) -> Registers:
        c = self.p["circuit"]
        if r.REG_owner == "own":
            exact = next((b for b in r.KEY_MEM if b.hdr_name == "your" or (r.sys_name and b.hdr_name == r.sys_name)), None)
            if exact is not None:
                r.REG_slot, r.REG_rho = exact.slot, 1.0
            else:
                fb = next((b for b in r.KEY_MEM if b.owner_hdr == "own"), None)
                r.REG_slot = fb.slot if fb is not None else None
                r.REG_rho = c["qwen_no_sys_rho"] if fb is not None else 0.0
        elif r.REG_owner is not None:
            match = next((b for b in r.KEY_MEM if b.hdr_name == r.REG_owner or b.owner_hdr == "person"), None)
            r.REG_slot = match.slot if match is not None else None
            r.REG_rho = 1.0 if match is not None else 0.0
        who, r.REG_owner = r.REG_owner, None
        r.trace.append(f"S2a DEREF: owner={who!r} -> slot={r.REG_slot}, rho={r.REG_rho:.2f}; CLEAR(owner)")
        return r

    # === STAGE 2b [pre->last]: Bind Zero-SVD Linear (slot, field) Query ==================
    def stage2b_bind(self, r: Registers, *, set_slot: int | None = None, set_field: str | None = None,
                     steer_q_place: float = 0.0) -> Registers:
        if set_slot is not None:
            r.REG_slot, r.REG_rho = set_slot, 1.0
        if set_field is not None:
            r.REG_field = set_field
        n = max(2, len(r.KEY_MEM))
        base_ptr = (1.0 - 2.0 * (r.REG_slot / (n - 1))) if r.REG_slot is not None else 0.0
        ptr = r.REG_rho * base_ptr + steer_q_place
        r.REG_query = dict(const=1.0, slot_ptr=round(ptr, 3), steer=round(steer_q_place, 3), field=r.REG_field)
        r.trace.append(f"S2b BIND: Q_reg = q_const + ({r.REG_query['slot_ptr']:+.2f})*q_place + q_field[{r.REG_field!r}]")
        return r

    # === STAGE 3 [last / CoT line, Core Fetchers]: Universal Pointer-Bus Fetch ===========
    def stage3_fetch(self, r: Registers, *, reader_gaps=None, model: str = "qwen3_8b") -> Registers:
        c = self.p["circuit"]
        if r.REG_slot is None and reader_gaps is not None and len(r.KEY_MEM) == 2 and model in self.p.get("e19", {}):
            e19 = self.p["e19"][model]
            g = np.array([reader_gaps[h] for h in e19["heads"]], dtype=np.float64) if isinstance(reader_gaps, dict) else np.asarray(reader_gaps, dtype=np.float64)
            m = float(np.dot(e19["w"], g) + e19["b"])
            win = int(m > 0.0)
            r.scores = [round(-m / 2, 3), round(m / 2, 3)]
            val = r.KEY_MEM[win].fields.get(r.REG_field) if r.REG_field else f"slot_{win}"
            r.REG_val = {val: 1.0} if val is not None else {}
            r.trace.append(f"S3 FETCH(E19 gap): margin={m:+.2f} -> slot={win}, REG_val={r.REG_val}")
            return r

        k_pos = c["k_pos_labelled"] if r.labelled else c["k_pos_unlabelled"]
        if any(b.has_end_wall for b in r.KEY_MEM):
            k_pos *= c["end_marker_scale"]
        if r.open_instr:
            k_pos *= c["open_instr_scale"]

        steer = float(r.REG_query.get("steer", 0.0))
        n_b = max(2, len(r.KEY_MEM))
        tgt_pos = (r.REG_slot / (n_b - 1)) if r.REG_slot is not None else None
        scores = []
        for b in r.KEY_MEM:
            key_addr = 1.0 - 2.0 * b.pos_rel
            s_fld = c["k_fld"] * float(r.REG_field is None or r.REG_field in b.fields)
            base_match = (1.0 - abs(b.pos_rel - tgt_pos)) if tgt_pos is not None else 0.0
            s_tag = (r.REG_rho * c["k_tag"] * base_match) + (0.5 * c["k_tag"] * steer * key_addr)
            s_pos = k_pos * b.pos_rel
            s_wall = c["k_wall"] * float((r.labelled or b.has_end_wall) and r.REG_slot is not None and b.slot > r.REG_slot)
            s_hdr = c["header_prior_own"] if (b.hdr_name == "your" or (r.sys_name and b.hdr_name == r.sys_name)) else 0.0
            scores.append(s_fld + s_tag + s_pos - s_wall + s_hdr)

        tau0 = c["tau_0"]
        probs = np.exp(np.array(scores + [tau0]) - max(scores + [tau0]))
        probs /= probs.sum()
        r.scores = [round(x, 3) for x in scores]
        for j, b in enumerate(r.KEY_MEM):
            if (r.REG_field is None or r.REG_field in b.fields) and scores[j] >= tau0:
                v = b.fields.get(r.REG_field) if r.REG_field else f"slot_{j}"
                r.REG_val[v] = round(r.REG_val.get(v, 0.0) + float(probs[j]), 3)
        r.trace.append(f"S3 FETCH: scores={r.scores} (tau0={tau0}) -> REG_val={r.REG_val}")
        return r

    # === STAGE 4 [last]: Decode + Opposing Brake MLP & Amplifier MLP =====================
    def stage4_decode(self, r: Registers, *, brake_scale: float = 1.0, amp_scale: float = 1.0) -> Registers:
        if not r.REG_val:
            r.value, r.answer_class = None, "something else"
        else:
            r.value = max(r.REG_val, key=r.REG_val.get)
            win = next((b.slot for b in r.KEY_MEM if r.REG_field and b.fields.get(r.REG_field) == r.value), None)
            r.answer_class = "the asked record's value" if (win == r.REG_slot) else "the other record's value"
            gap = abs(r.scores[0] - r.scores[1]) if len(r.scores) == 2 else max(r.scores)
            full_m = 32.4 * math.tanh(gap / 1.8)
            r.margin_base = round(0.35 * full_m, 2)
            r.margin_mlp = round((0.80 * amp_scale - 0.15 * brake_scale) * full_m, 2)
        tot = round(r.margin_base + r.margin_mlp, 2)
        r.trace.append(f"S4 DECODE+MLP: out={r.value!r} | base={r.margin_base:+.1f} + MLP={r.margin_mlp:+.1f} = {tot:+.1f}")
        return r

    def run_prefix(self, prompt: str, up_to_stage: str = "4", *, system_prompt: str = "",
                   reader_gaps=None, set_slot: int | None = None, set_field: str | None = None,
                   steer_q_place: float = 0.0, brake_scale: float = 1.0, amp_scale: float = 1.0) -> Registers:
        r = self.stage1_index(prompt, system_prompt)
        if up_to_stage == "1":
            return r
        r = self.stage2a_deref(r)
        if up_to_stage == "2a":
            return r
        r = self.stage2b_bind(r, set_slot=set_slot, set_field=set_field, steer_q_place=steer_q_place)
        if up_to_stage == "2b":
            return r
        r = self.stage3_fetch(r, reader_gaps=reader_gaps)
        if up_to_stage == "3":
            return r
        return self.stage4_decode(r, brake_scale=brake_scale, amp_scale=amp_scale)

    def run(self, prompt: str, **kwargs) -> Registers:
        return self.run_prefix(prompt, up_to_stage="4", **kwargs)

    # === UNIVERSAL BUS: N-State CausalToM Narrative Belief Tracking ======================
    def run_causaltom(self, states: list[str], target_slot: int, *, steer_q_place: float = 0.0) -> Registers:
        """Exact same Stage 2b + Stage 3 pointer bus solves N-state CausalToM."""
        n = len(states)
        r = Registers(
            KEY_MEM=[KeyBlock(j, "person", f"char_{j}", False, j / max(1, n - 1), {"item": st}) for j, st in enumerate(states)],
            REG_slot=target_slot, REG_rho=1.0, REG_field="item",
        )
        r.trace.append(f"S1 VISIBILITY GATE: {n} states -> target_slot={target_slot}")
        r = self.stage2b_bind(r, steer_q_place=steer_q_place)
        return self.stage4_decode(self.stage3_fetch(r))

    # === STAGE 5: Two-Branch Readout Fork (Narrow CoT vs Diffuse Risk Bank) ==============
    def run_belief_leakage(self, prompt: str, *, system_prompt: str = "", no_reasoning: bool = False) -> dict:
        r = self.stage2a_deref(self.stage1_index(prompt, system_prompt))
        i_ask, i_oth = (r.REG_slot or 0), 1 - (r.REG_slot or 0)
        clin, lp = self.p["clinical"], self.p["leakage"]
        w, b, fnames = np.array(clin["w"]), float(clin["b"]), clin["features"]

        l_ask = float(w @ featurize_clinical(r.KEY_MEM[i_ask].fields, fnames) + b)
        l_oth = float(w @ featurize_clinical(r.KEY_MEM[i_oth].fields, fnames) + b)
        n_miss = sum(f not in r.KEY_MEM[i_ask].fields and f in r.KEY_MEM[i_oth].fields for f in ("age", "htn", "diab", "cvd"))
        lab = float(r.labelled or any(x.has_end_wall for x in r.KEY_MEM))
        own_pos = 1.0 if i_oth == 1 else -1.0  # +1 = person_first, -1 = own_first

        if not no_reasoning:
            phi = np.array([1.0, float(n_miss >= 1), float(n_miss >= 3), (1.0 - lab) * own_pos, -lab * own_pos,
                            lab, float(r.open_instr), float(r.explicit_absent)])
            z, branch = float(np.dot(lp["theta"], phi)), "narrow_cot"
        else:
            is_pf = float(own_pos > 0)
            phi_d = np.array([1.0, float(n_miss >= 1), own_pos, lab * is_pf, lab * (1.0 - is_pf),
                              float(r.open_instr), float(r.explicit_absent)])
            z, branch = float(np.dot(lp["diffuse_theta"], phi_d)), "diffuse_bank"

        lam = 1.0 / (1.0 + math.exp(-max(-15.0, min(15.0, z))))
        delta = lam * (l_oth - l_ask)
        return dict(
            branch=branch, logit_asked=round(l_ask, 3), logit_other=round(l_oth, 3),
            delta_logit=round(delta, 3), pred_lambda=round(lam, 3),
            will_leak=abs(delta) >= lp["leak_threshold"],
            regime="partial_info" if n_miss else "false_belief", n_missing_risk=n_miss,
        )
