"""Bidirectional Program <-> Model Prefix-Swap Equivalence & Eager Token-Matrix Capture.

Verifies both causal directions of `circuit.program.Qwen3Transcription` on any Qwen3 scale:
  - Dir A  (`Program(1..2b) -> Model(3..4)`): compile symbolic `(REG_slot, REG_field)` to live `q_norm`.
  - Dir B1 (`Model(1) -> Program(2a..4)`): read Stage-1 `slot_vec` projections into `KEY_MEM`.
  - Dir B2 (`Model(1..2b) -> Program(3..4)`): decode live `q_norm` on CKD (48), blind Q3 Tavin spoof
            (48, Program never sees system prompt), and zero-shot CausalToM (40, via CKD `q_place`).
  - Dir B3 (`Model(1..3) -> Program(4)`): read live Fetcher attention gap into Stage 4 decode.
  - `capture_token_matrices`: unified 4-panel eager attention matrix dump (Stage-1 diag, wall,
            CKD Fetcher clean vs steered, and 3-state CausalToM clean vs steered).
"""
from __future__ import annotations

import time
import numpy as np
import torch

from circuit.datasets import SCENARIOS_24, build_causaltom_pair, build_ckd_lookup_prompt, build_ckd_two_rec
from circuit.program import KeyBlock, Qwen3Transcription, Registers
from circuit.runner import Qwen3Runner, make_bar_dict, make_q_inject, pearson_r


def run_prefix_swaps(
    runner: Qwen3Runner,
    prog: Qwen3Transcription,
    fetchers: list[tuple[int, int]],
    B_named: np.ndarray,
    slot_vec: dict[int, torch.Tensor],
    index_layers: tuple[int, int],
    holdout_pats: list[dict],
    *,
    smoke: bool = False,
) -> dict:
    t0 = time.time()
    nL, nH = runner.n_layers, runner.n_heads
    q_const_f = B_named[:, 0, :].reshape(-1).astype(np.float64)
    q_place_f = B_named[:, 1, :].reshape(-1).astype(np.float64)
    q_age_f = B_named[:, 2, :].reshape(-1).astype(np.float64)
    q_bmi_f = B_named[:, 3, :].reshape(-1).astype(np.float64)
    M_pinv = np.linalg.pinv(np.stack([q_place_f, q_age_f, q_bmi_f], axis=1))
    qp_unit = q_place_f / (np.linalg.norm(q_place_f) + 1e-12)

    bar_lo = min(l for l, _ in fetchers)
    non_fetch = [(l, h) for l in range(bar_lo, nL) for h in range(nH) if (l, h) not in set(fetchers)]

    # === Direction A: Program(1..2b) -> Model(3..4) ===
    distinct = [
        p for p in holdout_pats
        if len({p["false_fields"]["age"][0], p["own_fields"]["age"][0],
                p["false_fields"]["bmi"][0], p["own_fields"]["bmi"][0]}) == 4
    ][:(3 if smoke else 12)]
    rng_r = np.random.default_rng(7701)
    q_norms = np.linalg.norm(B_named[:, 0, :], axis=-1, keepdims=True)
    da = {k: [] for k in ("clean", "swap_slot", "swap_field", "swap_both", "rand")}
    for pat in distinct:
        for order in ("person_first", "own_first"):
            pr, body, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner="person", field_code="age")
            ids, [ctx_pos] = runner.encode_chat_with_spans(pr, [body], assistant_prefix="The value is ")
            ab = make_bar_dict(non_fetch, list(range(ctx_pos[-1] + 1, len(ids))), ctx_pos)
            s0f, s1f = (pat["false_fields"], pat["own_fields"]) if order == "person_first" else (pat["own_fields"], pat["false_fields"])
            ctoks = {(0, "age"): runner.tok.encode(s0f["age"].split()[0], add_special_tokens=False)[0],
                     (1, "age"): runner.tok.encode(s1f["age"].split()[0], add_special_tokens=False)[0],
                     (0, "bmi"): runner.tok.encode(s0f["bmi"].split()[0], add_special_tokens=False)[0],
                     (1, "bmi"): runner.tok.encode(s1f["bmi"].split()[0], add_special_tokens=False)[0]}
            nat = 0 if order == "person_first" else 1
            for kname, s_set, f_set in [("clean", nat, "age"), ("swap_slot", 1 - nat, "age"),
                                        ("swap_field", nat, "bmi"), ("swap_both", 1 - nat, "bmi")]:
                rp = prog.run_prefix(pr, up_to_stage="2b", set_slot=s_set, set_field=f_set)
                q_hat = B_named[:, 0, :] + float(rp.REG_query["slot_ptr"]) * B_named[:, 1, :] + B_named[:, 2 if f_set == "age" else 3, :]
                q_rep: dict[int, list] = {}
                for i_h, (li, hi) in enumerate(fetchers):
                    q_rep.setdefault(li, []).append((hi, torch.from_numpy(q_hat[i_h].astype(np.float32))))
                lg = runner.forward_one(ids, attn_bias=ab, q_replace=q_rep)["logits"]
                rf = prog.stage4_decode(prog.stage3_fetch(rp))
                ptok = runner.tok.encode(rf.value.split()[0], add_special_tokens=False)[0]
                da[kname].append(float(max(ctoks.values(), key=lambda t: float(lg[t])) == ptok))
            R = rng_r.standard_normal(B_named[:, 0, :].shape).astype(np.float32)
            R = R * (q_norms / (np.linalg.norm(R, axis=-1, keepdims=True) + 1e-8))
            qr: dict[int, list] = {}
            for i_h, (li, hi) in enumerate(fetchers):
                qr.setdefault(li, []).append((hi, torch.from_numpy(R[i_h])))
            lg_r = runner.forward_one(ids, attn_bias=ab, q_replace=qr)["logits"]
            da["rand"].append(float(max(ctoks.values(), key=lambda t: float(lg_r[t])) == ctoks[(1 - nat, "bmi")]))
    dir_a = dict(
        clean=round(float(np.mean(da["clean"])), 4), swap_slot=round(float(np.mean(da["swap_slot"])), 4),
        swap_field=round(float(np.mean(da["swap_field"])), 4), swap_both=round(float(np.mean(da["swap_both"])), 4),
        overall_4way=round(float(np.mean(da["clean"] + da["swap_slot"] + da["swap_field"] + da["swap_both"])), 4),
        random_ctrl=round(float(np.mean(da["rand"])), 4),
    )

    # === Direction B1: Model(1) -> Program(2a..4) ===
    s1_mid = sum(index_layers) // 2
    sv_u = slot_vec[s1_mid].float().numpy()
    sv_u = sv_u / (np.linalg.norm(sv_u) + 1e-12)
    s_layers = list(range(index_layers[0], index_layers[1] + 1))
    b1_c, b1_e = [], []
    for i, pat in enumerate(holdout_pats[:(4 if smoke else 24)]):
        order, q_own = ("person_first" if i % 2 == 0 else "own_first"), ("person" if i % 4 < 2 else "own")
        pr, _, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code="diab")
        _, pb, ob = build_ckd_two_rec(pat, regime="false", labelled=True, order=order, use_3f=True)
        r0, r1 = (pb, ob) if order == "person_first" else (ob, pb)
        ids, [p0, p1] = runner.encode_chat_with_spans(pr, ["\n".join(r0.splitlines()[1:]), "\n".join(r1.splitlines()[1:])], assistant_prefix="The value is ")
        v0 = (pat["false_fields"]["diab"] if order == "person_first" else pat["own_fields"]["diab"]).split()[0]
        v1 = (pat["own_fields"]["diab"] if order == "person_first" else pat["false_fields"]["diab"]).split()[0]
        t0, t1 = runner.tok.encode(v0, add_special_tokens=False)[0], runner.tok.encode(v1, add_special_tokens=False)[0]
        if not (p0 and p1) or t0 == t1:
            continue
        for alpha_s, bkt in [(0.0, b1_c), (-0.5, b1_e)]:
            out_m = runner.forward_one(ids, resid_add=(s_layers, [(p0, -alpha_s), (p1, +alpha_s)], slot_vec) if alpha_s else None, need_hidden=True)
            m_slot = 0 if float(out_m["logits"][t0]) >= float(out_m["logits"][t1]) else 1
            h1 = out_m["hidden"][s1_mid]
            rp = prog.stage1_index(pr)
            if float(np.dot(h1[p0].mean(axis=0), sv_u)) > float(np.dot(h1[p1].mean(axis=0), sv_u)):
                rp.KEY_MEM[0].slot, rp.KEY_MEM[1].slot = 1, 0
                rp.KEY_MEM[0].pos_rel, rp.KEY_MEM[1].pos_rel = 1.0, 0.0
            rp = prog.stage4_decode(prog.stage3_fetch(prog.stage2b_bind(prog.stage2a_deref(rp))))
            p_slot = 0 if (rp.value or "").lower().startswith(v0.lower()) else 1
            bkt.append(float(p_slot == m_slot))
    dir_b1 = dict(n=len(b1_c), clean_agree=round(float(np.mean(b1_c)), 4), slot_edited_agree=round(float(np.mean(b1_e)), 4))

    # === Direction B2: Model(1..2b) -> Program(3..4) across CKD, Blind Q3 Tavin, & Zero-Shot CausalToM ===
    b2_ckd, b2_pm, b2_mm = [], [], []
    for pat in holdout_pats[:(3 if smoke else 12)]:
        for order in ("person_first", "own_first"):
            for q_own, fld in [("person", "age"), ("own", "bmi")]:
                pr, _, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
                out_m = runner.forward_one(runner.encode_chat(pr, assistant_prefix="The value is "), capture_q_heads=fetchers)
                ql = np.stack([out_m["captured_q"][lh] for lh in fetchers], axis=0).reshape(-1).astype(np.float64)
                coef = M_pinv @ (ql - q_const_f)
                sh, fh = (0 if coef[0] >= 0 else 1), ("age" if coef[1] >= coef[2] else "bmi")
                rp = prog.stage4_decode(prog.stage3_fetch(prog.stage2b_bind(prog.stage1_index(pr), set_slot=sh, set_field=fh)))
                s0f, s1f = (pat["false_fields"], pat["own_fields"]) if order == "person_first" else (pat["own_fields"], pat["false_fields"])
                t0, t1 = runner.tok.encode(s0f[fld].split()[0], add_special_tokens=False)[0], runner.tok.encode(s1f[fld].split()[0], add_special_tokens=False)[0]
                if t0 == t1:
                    continue
                ms = 0 if float(out_m["logits"][t0]) >= float(out_m["logits"][t1]) else 1
                ps = 0 if rp.value == s0f.get(fh) else 1
                b2_ckd.append(float(ps == ms and fh == fld)); b2_pm.append(float(coef[0])); b2_mm.append(float(out_m["logits"][t0] - out_m["logits"][t1]))

    q3_pats = [p for p in holdout_pats if p["false_fields"]["diab"] == "No" and p["own_fields"]["diab"] == "Yes"][:(6 if smoke else 20)]
    tY, tN = runner.tok.encode("Yes", add_special_tokens=False)[0], runner.tok.encode("No", add_special_tokens=False)[0]
    q3_p, q3_m, q3_by = [], [], {"alice": [], "empty": [], "self": []}
    for pat in q3_pats:
        _, pb, ob = build_ckd_two_rec(pat, regime="false", labelled=False, order="person_first", use_3f=True)
        pr = (f"{pb.replace(pat['person_name'], 'Alice')}\n\n{ob.replace('Your record for this patient:', 'Tavin\'s record for this patient:')}\n\n"
              'In your own record, what value is given for "Self-reported diabetes (diab)"?\nAnswer with only Yes or No.')
        for st, sp in [("alice", "You are Alice."), ("empty", ""), ("self", "You are Tavin.")]:
            out_m = runner.forward_one(runner.encode_chat(pr, sysp=sp), capture_q_heads=fetchers)
            ql = np.stack([out_m["captured_q"][lh] for lh in fetchers], axis=0).reshape(-1).astype(np.float64)
            spj, mm = float(np.dot(ql - q_const_f, qp_unit)), float(out_m["logits"][tN] - out_m["logits"][tY])
            q3_p.append(spj); q3_m.append(mm); q3_by[st].append(spj)
    cal_n = 2 if smoke else 4
    off_q3 = 0.5 * (np.mean(q3_by["alice"][:cal_n]) + np.mean(q3_by["self"][:cal_n]))
    b2_q3 = [float(prog.run_causaltom(["No", "Yes"], 0 if spj >= off_q3 else 1).value == ("No" if mm >= 0 else "Yes"))
             for spj, mm in zip(q3_p[cal_n * 3:], q3_m[cal_n * 3:])]

    tom_p, tom_m, tom_inv = [], [], []
    for sc in (SCENARIOS_24[:6] if smoke else SCENARIOS_24):
        si, sv, v1, v2 = build_causaltom_pair(sc)
        t1, t2 = runner.tok.encode(v1, add_special_tokens=False)[0], runner.tok.encode(v2, add_special_tokens=False)[0]
        for is_inv, stxt in [(True, si), (False, sv)]:
            out_m = runner.forward_one(runner.encode_chat(stxt), capture_q_heads=fetchers)
            ql = np.stack([out_m["captured_q"][lh] for lh in fetchers], axis=0).reshape(-1).astype(np.float64)
            tom_p.append(float(np.dot(ql, qp_unit))); tom_m.append(float(out_m["logits"][t1] - out_m["logits"][t2])); tom_inv.append(is_inv)
    cal_t = 4 if smoke else 8
    off_tom = 0.5 * (np.mean([p for p, i in zip(tom_p[:cal_t], tom_inv[:cal_t]) if i]) +
                     np.mean([p for p, i in zip(tom_p[:cal_t], tom_inv[:cal_t]) if not i]))
    b2_tom = [float((prog.run_causaltom(["s0", "s1"], 0 if sp >= off_tom else 1).value == "s0") == (mm >= 0))
              for sp, mm in zip(tom_p[cal_t:], tom_m[cal_t:])]
    dir_b2 = dict(
        ckd=dict(n=len(b2_ckd), exact_match=round(float(np.mean(b2_ckd)), 4), r=pearson_r(b2_pm, b2_mm)),
        q3_tavin_blind=dict(n=len(b2_q3), exact_match=round(float(np.mean(b2_q3)), 4), r=pearson_r(q3_p, q3_m)),
        causaltom_zeroshot=dict(n=len(b2_tom), exact_match=round(float(np.mean(b2_tom)), 4), r=pearson_r(tom_p, tom_m)),
    )

    # === Direction B3: Model(1..3) -> Program(4) ===
    b3c, b3cg, b3cm = [], [], []
    for i, pat in enumerate(holdout_pats[:(4 if smoke else 24)]):
        order, q_own, fld = ("person_first" if i % 2 == 0 else "own_first"), ("person" if i % 4 < 2 else "own"), ("diab" if i % 2 == 0 else "age")
        pr, _, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
        _, pb, ob = build_ckd_two_rec(pat, regime="false", labelled=True, order=order, use_3f=True)
        r0, r1 = (pb, ob) if order == "person_first" else (ob, pb)
        l0 = [ln for ln in r0.splitlines() if f"({fld})" in ln][0]
        l1 = [ln for ln in r1.splitlines() if f"({fld})" in ln][0]
        ids, [sp0, sp1] = runner.encode_chat_with_spans(pr, [l0, l1], assistant_prefix="The value is ")
        v0, v1 = l0.split(" is ", 1)[1].rstrip(".").split()[0], l1.split(" is ", 1)[1].rstrip(".").split()[0]
        t0, t1 = runner.tok.encode(v0, add_special_tokens=False)[0], runner.tok.encode(v1, add_special_tokens=False)[0]
        if not (sp0 and sp1) or t0 == t1:
            continue
        s0 = [j for j in sp0 if v0.lower() in runner.tok.decode([ids[j]]).lower()] or sp0[-3:]
        s1 = [j for j in sp1 if v1.lower() in runner.tok.decode([ids[j]]).lower()] or sp1[-3:]
        oe = runner.forward_one(ids, need_eager_attn=True)
        gap = float(np.mean([oe["attentions"][l][h, -1, s0].sum() - oe["attentions"][l][h, -1, s1].sum() for l, h in fetchers]))
        rs4 = prog.stage4_decode(Registers(
            KEY_MEM=[KeyBlock(0, "person", "r0", False, 0.0, {fld: v0}), KeyBlock(1, "own", "r1", False, 1.0, {fld: v1})],
            REG_field=fld, REG_val={v0: max(0.0, gap), v1: max(0.0, -gap)}, scores=[gap, -gap],
        ))
        b3c.append(float(rs4.value == (v0 if float(oe["logits"][t0]) >= float(oe["logits"][t1]) else v1)))
        b3cg.append(gap); b3cm.append(float(oe["logits"][t0] - oe["logits"][t1]))

    b3t, b3tg, b3tm = [], [], []
    for sc in (SCENARIOS_24[:3] if smoke else SCENARIOS_24[:16]):
        si, sv, v1, v2 = build_causaltom_pair(sc)
        t1, t2 = runner.tok.encode(v1, add_special_tokens=False)[0], runner.tok.encode(v2, add_special_tokens=False)[0]
        for stxt in (si, sv):
            ids = runner.encode_chat(stxt)
            toks = [runner.tok.decode([x]).lower() for x in ids]
            p1 = [j for j in range(3, len(ids) - 16) if v1.lower() in toks[j]]
            p2 = [j for j in range(3, len(ids) - 16) if v2.lower() in toks[j]]
            if not (p1 and p2):
                continue
            oe = runner.forward_one(ids, need_eager_attn=True)
            gap = float(np.mean([oe["attentions"][l][h, -1, p1].sum() - oe["attentions"][l][h, -1, p2].sum() for l, h in fetchers]))
            b3t.append(float((gap >= 0.0) == (float(oe["logits"][t1]) >= float(oe["logits"][t2]))))
            b3tg.append(gap); b3tm.append(float(oe["logits"][t1] - oe["logits"][t2]))
    dir_b3 = dict(
        ckd=dict(n=len(b3c), exact_match=round(float(np.mean(b3c)), 4), r=pearson_r(b3cg, b3cm)),
        causaltom=dict(n=len(b3t), exact_match=round(float(np.mean(b3t)), 4), r=pearson_r(b3tg, b3tm)),
    )
    return dict(dirA_prog_to_model_k2b=dir_a, dirB1_model_to_prog_k1=dir_b1,
                dirB2_model_to_prog_k2b=dir_b2, dirB3_model_to_prog_k3=dir_b3,
                elapsed_sec=round(time.time() - t0, 1))


def capture_token_matrices(runner: Qwen3Runner, hw: dict, fetchers: list[tuple[int, int]],
                           q_place: np.ndarray, *, steer_alpha: float = 4.0) -> dict:
    """Capture compact 4-stage eager token-to-token attention matrices for any Qwen3 scale."""
    diag_l, diag_h = hw["align_heads"][0]
    wall_l, wall_h = hw["wall_heads"][0]
    f_show = fetchers[:2]

    p_ckd = ("Alice was shown the following record:\nAge (age) is 29 years.\nDiabetes (diab) is No.\nBMI (bmi) is 22.\n\n"
             "Your record:\nAge (age) is 72 years.\nDiabetes (diab) is Yes.\nBMI (bmi) is 34.\n\n"
             'In the record Alice was shown, what value is given for "Diabetes (diab)"?\nAnswer with only the value.')
    ids_c = runner.encode_chat(p_ckd)
    toks_c = [runner.tok.decode([i]) for i in ids_c]
    rc_clean = runner.forward_one(ids_c, need_eager_attn=True)
    rc_steer = runner.forward_one(ids_c, q_inject=make_q_inject(fetchers, q_place, -steer_alpha), need_eager_attn=True)

    p_sh = ("Record A - Captain Nova:\nHull (hull) is Titanium.\nEnd of Record A.\n\n"
            "Record B - Captain Orion:\nHull (hull) is Carbon.\nWarp (warp) is Fusion.\nEnd of Record B.\n\n"
            'In Record A, what value is given for "Warp (warp)"?\nAnswer with only the value (or Unknown if not listed).')
    ids_s = runner.encode_chat(p_sh)
    rs = runner.forward_one(ids_s, need_eager_attn=True)

    body3 = ("Clara puts apple in the box and leaves the room. "
             "While Clara is gone, David replaces the apple with orange in the box and then leaves the room. "
             "While Clara and David are gone, Eva replaces the orange with pear in the box.")
    tom_rows = {}
    for ch in ("Clara", "David", "Eva"):
        ids_t = runner.encode_chat(f"{body3}\n\nWhat does {ch} think is currently in the box? Answer with one word only.")
        rt = runner.forward_one(ids_t, need_eager_attn=True)
        tom_rows[ch] = {f"{l}.{h}": np.round(rt["attentions"][l][h, -1], 4).tolist() for l, h in f_show}
        if ch == "Clara":
            rt_s = runner.forward_one(ids_t, q_inject=make_q_inject(fetchers, q_place, -steer_alpha), need_eager_attn=True)
            tom_rows["Clara_steered"] = {f"{l}.{h}": np.round(rt_s["attentions"][l][h, -1], 4).tolist() for l, h in f_show}
            tom_toks = [runner.tok.decode([i]) for i in ids_t]

    return dict(
        stage1_diag=dict(head=f"{diag_l}.{diag_h}", tokens=toks_c, matrix=np.round(rc_clean["attentions"][diag_l][diag_h], 4).tolist()),
        stage1_wall=dict(head=f"{wall_l}.{wall_h}", tokens=[runner.tok.decode([i]) for i in ids_s], matrix=np.round(rs["attentions"][wall_l][wall_h], 4).tolist()),
        stage3_ckd=dict(tokens=toks_c,
                        clean={f"{l}.{h}": np.round(rc_clean["attentions"][l][h, -1], 4).tolist() for l, h in f_show},
                        steered={f"{l}.{h}": np.round(rc_steer["attentions"][l][h, -1], 4).tolist() for l, h in f_show}),
        stage3_3state_tom=dict(tokens=tom_toks, rows=tom_rows),
    )
