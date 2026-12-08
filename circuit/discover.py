"""Zero-Prior 4-Stage Circuit Discovery, Vector Fitting & Core Verification (8B, 14B, 32B).

Replaces the 4 duplicated discovery/fitting scripts with one model-agnostic pipeline:
  1. Stage 1 & 2a eager scans (parallel diagonal alignment, causal boundary wall, lexical DEREF).
  2. Stage 3 Fetcher auto-discovery (value-attention gap) & Stage 4 Decoder discovery (SDPA DLA).
  3. Zero-SVD Named Query Registers (`B_named`, `q_place`, `q_fdiff_matched`), all-layer residual
     `slot_vec`, and GQA-exact `k_norm` `k_place` address vectors — fitted strictly on `fit_pats`.
  4. Core Fetcher sufficiency curve vs 10 layer-matched random nulls + 4-way `age <-> bmi` cross-swap.
  5. Single-layer Stage-4 Brake vs Amplifier MLP sweep (lookup margin, digit entropy, clinical choice).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
import numpy as np
import torch

from circuit.datasets import (
    build_ckd_choice_prompt, build_ckd_lookup_prompt,
    build_ckd_prob_prompt, build_ckd_two_rec,
)
from circuit.runner import (
    Qwen3Runner, make_bar_dict, sample_layer_matched_heads,
)


def scan_stage1_and_stage2(runner: Qwen3Runner) -> dict:
    """Zero-prior eager attention scan for Stage-1 alignment, Stage-1 boundary wall, and Stage-2a DEREF."""
    nL, nH = runner.n_layers, runner.n_heads
    p_ckd = (
        "Alice was shown the following record:\nAge (age) is 29 years.\nDiabetes (diab) is No.\nBMI (bmi) is 22.\n\n"
        "Your record:\nAge (age) is 72 years.\nDiabetes (diab) is Yes.\nBMI (bmi) is 34.\n\n"
        'In the record Alice was shown, what value is given for "Diabetes (diab)"?\nAnswer with only the value.'
    )
    ids = runner.encode_chat(p_ckd)
    toks = [runner.tok.decode([i]) for i in ids]
    age_p = [i for i, t in enumerate(toks) if t.strip() == "Age"]
    bmi_p = [i for i, t in enumerate(toks) if t.strip() == "BMI"]
    ali_p = [i for i, t in enumerate(toks) if t.strip() == "Alice"]
    off = age_p[1] - age_p[0]
    r2_lo, r2_hi = age_p[1], min(len(toks), bmi_p[1] + 5)
    hdr_cols = list(range(ali_p[0], min(len(toks), ali_p[0] + 6)))
    q_own, q_end = ali_p[-1], len(toks) - 1

    att_ckd = runner.forward_one(ids, need_eager_attn=True)["attentions"]
    diag_s, s2a_s, s2b_s = [], [], []
    for l in range(max(1, nL // 10), int(nL * 0.68)):
        A = att_ckd[l]
        for h in range(nH):
            sc = [A[h, i, max(0, i - off - 1):min(len(ids), i - off + 2)].sum()
                  for i in range(r2_lo, r2_hi) if 1 <= i - off < len(ids) - 1]
            diag_s.append((float(np.mean(sc)) if sc else 0.0, l, h))
    for l in range(int(nL * 0.25), int(nL * 0.78)):
        A = att_ckd[l]
        for h in range(nH):
            s2a_s.append((float(A[h, q_own, hdr_cols].sum()), l, h))
            s2b_s.append((float(A[h, q_end, max(0, q_own - 1):min(len(ids), q_own + 2)].sum()), l, h))

    p_ship = (
        "Record A - Captain Nova:\nHull (hull) is Titanium.\nEnd of Record A.\n\n"
        "Record B - Captain Orion:\nHull (hull) is Carbon.\nWarp (warp) is Fusion.\nEnd of Record B.\n\n"
        'In Record A, what value is given for "Warp (warp)"?\nAnswer with only the value (or Unknown if not listed).'
    )
    ids_s = runner.encode_chat(p_ship)
    toks_s = [runner.tok.decode([i]) for i in ids_s]
    end_p = [i for i, t in enumerate(toks_s) if "End" in t]
    wall_cols = list(range(end_p[0], min(len(toks_s), end_p[0] + 6)))
    recB_rows = list(range([i for i, t in enumerate(toks_s) if "Orion" in t][0], end_p[1]))
    att_sh = runner.forward_one(ids_s, need_eager_attn=True)["attentions"]
    wall_s = [
        (float(att_sh[l][h][np.ix_(recB_rows, wall_cols)].sum(axis=1).mean()), l, h)
        for l in range(max(1, nL // 10), int(nL * 0.68)) for h in range(nH)
    ]
    for arr in (diag_s, wall_s, s2a_s, s2b_s):
        arr.sort(reverse=True)
    return dict(
        top_align=[[l, h, round(s, 4)] for s, l, h in diag_s[:8]],
        top_wall=[[l, h, round(s, 4)] for s, l, h in wall_s[:8]],
        top_deref=[[l, h, round(s, 4)] for s, l, h in s2a_s[:6]],
        top_bind=[[l, h, round(s, 4)] for s, l, h in s2b_s[:6]],
    )


def discover_fetchers_attn(runner: Qwen3Runner, fit_pats: list[dict], *,
                           min_layer: int, max_layer: int, max_k: int = 60, smoke: bool = False) -> list[dict]:
    """Rank Stage-3 Fetcher heads by net attention onto the asked record's value minus distractor value."""
    nL, nH = runner.n_layers, runner.n_heads
    gap_sum = np.zeros((nL, nH), dtype=np.float64)
    cnt = 0
    for idx_p, pat in enumerate(fit_pats[:(3 if smoke else 12)]):
        for order in ("person_first", "own_first"):
            q_own = "person" if idx_p % 2 == 0 else "own"
            fld = "diab" if idx_p % 2 == 0 else "age"
            pr, _, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
            _, p_blk, o_blk = build_ckd_two_rec(pat, regime="false", labelled=True, order=order, use_3f=True)
            tag_k = f"({fld})"
            t_blk, o_b = (p_blk, o_blk) if q_own == "person" else (o_blk, p_blk)
            t_ln = [ln for ln in t_blk.splitlines() if tag_k in ln][0]
            o_ln = [ln for ln in o_b.splitlines() if tag_k in ln][0]
            ids, [p_t, p_o] = runner.encode_chat_with_spans(pr, [t_ln, o_ln], assistant_prefix="The value is ")
            if not p_t or not p_o:
                continue
            att = runner.forward_one(ids, need_eager_attn=True)["attentions"]
            for l in range(min_layer, min(max_layer, nL)):
                gap_sum[l] += att[l][:, -1, p_t[-4:]].sum(axis=1) - att[l][:, -1, p_o[-4:]].sum(axis=1)
            cnt += 1
    gap_mean = gap_sum / max(1, cnt)
    ranked = sorted(
        [dict(layer=l, head=h, gap=round(float(gap_mean[l, h]), 4))
         for l in range(min_layer, min(max_layer, nL)) for h in range(nH)],
        key=lambda r: r["gap"], reverse=True,
    )
    return ranked[:max_k]


@torch.no_grad()
def discover_decoders_dla(runner: Qwen3Runner, fit_pats: list[dict], *,
                          min_layer: int, max_k: int = 10, smoke: bool = False) -> list[dict]:
    """SDPA-fast Direct Logit Attribution (DLA) ranking late Stage-4 Decoder heads."""
    nL, nH, d = runner.n_layers, runner.n_heads, runner.head_dim
    W_U = runner.lm.lm_head.weight
    dla_sum, cnt = np.zeros((nL, nH), dtype=np.float64), 0
    for idx_p, pat in enumerate(fit_pats[:(4 if smoke else 16)]):
        for order in ("person_first", "own_first"):
            q_own = "person" if idx_p % 2 == 0 else "own"
            fld = "diab" if idx_p % 2 == 0 else "age"
            pr, _, _, tgt, oth = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
            t_t = runner.tok.encode(tgt.split()[0], add_special_tokens=False)[0]
            t_o = runner.tok.encode(oth.split()[0], add_special_tokens=False)[0]
            if t_t == t_o:
                continue
            ids = runner.encode_chat(pr, assistant_prefix="The value is ")
            inp = torch.tensor([ids], dtype=torch.long, device=runner.device)
            u_dir = (W_U[t_t].float() - W_U[t_o].float()).to(runner.device)
            cap_z, hs = {}, []
            for l in range(min_layer, nL):
                def make_hk(li):
                    return lambda mod, a: cap_z.__setitem__(li, a[0][0, -1].float())
                hs.append(runner.lm.model.layers[l].self_attn.o_proj.register_forward_pre_hook(make_hk(l)))
            try:
                _ = runner.lm(input_ids=inp, use_cache=False)
                for l in range(min_layer, nL):
                    W_o = runner.lm.model.layers[l].self_attn.o_proj.weight.float()
                    dla_sum[l] += (cap_z[l] * torch.mv(W_o.t(), u_dir)).view(nH, d).sum(dim=-1).cpu().numpy()
                cnt += 1
            finally:
                for h in hs:
                    h.remove()
                del inp, cap_z
    dla_mean = dla_sum / max(1, cnt)
    ranked = sorted(
        [dict(layer=l, head=h, dla=round(float(dla_mean[l, h]), 4))
         for l in range(min_layer, nL) for h in range(nH)],
        key=lambda r: r["dla"], reverse=True,
    )
    return ranked[:max_k]


def fit_named_registers(runner: Qwen3Runner, fetchers: list[tuple[int, int]],
                        fit_pats: list[dict], smoke: bool = False) -> dict:
    """Fit zero-SVD linear query basis B_named = [q_const, q_place, q_age, q_bmi] on fit_pats."""
    cells: dict[tuple[int, str], list[np.ndarray]] = {(s, f): [] for s in (0, 1) for f in ("age", "bmi")}
    for pat in fit_pats[:(4 if smoke else 16)]:
        for order in ("person_first", "own_first"):
            for q_own in ("person", "own"):
                slot = 0 if ((q_own == "person") == (order == "person_first")) else 1
                for fld in ("age", "bmi"):
                    pr, _, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
                    cap = runner.forward_one(runner.encode_chat(pr, assistant_prefix="The value is "),
                                             capture_q_heads=fetchers)["captured_q"]
                    cells[(slot, fld)].append(np.stack([cap[lh] for lh in fetchers], axis=0))
    m = {k: np.mean(v, axis=0).astype(np.float32) for k, v in cells.items()}
    q_const = 0.25 * (m[(0, "age")] + m[(1, "age")] + m[(0, "bmi")] + m[(1, "bmi")])
    q_place = 0.25 * ((m[(0, "age")] + m[(0, "bmi")]) - (m[(1, "age")] + m[(1, "bmi")]))
    q_age = 0.5 * (m[(0, "age")] + m[(1, "age")]) - q_const
    q_bmi = 0.5 * (m[(0, "bmi")] + m[(1, "bmi")]) - q_const
    B_named = np.stack([q_const, q_place, q_age, q_bmi], axis=1).astype(np.float32)
    qf = q_age - q_bmi
    q_fdiff_matched = (qf * (np.linalg.norm(q_place, axis=-1, keepdims=True) / (np.linalg.norm(qf, axis=-1, keepdims=True) + 1e-8))).astype(np.float32)
    return dict(B_named=B_named, q_place=q_place, q_fdiff_matched=q_fdiff_matched)


def fit_slot_vec(runner: Qwen3Runner, fit_pats: list[dict], smoke: bool = False) -> dict[int, torch.Tensor]:
    """Fit all-layer residual Stage-1 slot direction mean(Rec 2 lines - Rec 1 lines) on fit_pats."""
    diffs: dict[int, list[np.ndarray]] = {l: [] for l in range(runner.n_layers)}
    for pat in fit_pats[:(3 if smoke else 16)]:
        for order in ("person_first", "own_first"):
            body, p_blk, o_blk = build_ckd_two_rec(pat, regime="false", labelled=False, order=order)
            rec0, rec1 = (p_blk, o_blk) if order == "person_first" else (o_blk, p_blk)
            ids, [p0, p1] = runner.encode_chat_with_spans(body, ["\n".join(rec0.splitlines()[1:]), "\n".join(rec1.splitlines()[1:])])
            if p0 and p1:
                rh = runner.forward_one(ids, need_hidden=True)["hidden"]
                for l in range(runner.n_layers):
                    diffs[l].append(rh[l][p1].mean(axis=0) - rh[l][p0].mean(axis=0))
    return {l: torch.from_numpy(np.mean(v, axis=0).astype(np.float32)) for l, v in diffs.items() if v}


def fit_k_place(runner: Qwen3Runner, fit_pats: list[dict], layers: list[int],
                smoke: bool = False) -> dict[tuple[int, int], np.ndarray]:
    """Fit GQA-exact rank-1 Stage-1 key address vector mean(k_norm[Rec 2] - k_norm[Rec 1]) on fit_pats."""
    diffs: dict[tuple[int, int], list[np.ndarray]] = {(l, kvh): [] for l in layers for kvh in range(runner.n_kv_heads)}
    for pat in fit_pats[:(3 if smoke else 16)]:
        for order in ("person_first", "own_first"):
            body, p_blk, o_blk = build_ckd_two_rec(pat, regime="false", labelled=False, order=order)
            rec0, rec1 = (p_blk, o_blk) if order == "person_first" else (o_blk, p_blk)
            ids, [p0, p1] = runner.encode_chat_with_spans(body, ["\n".join(rec0.splitlines()[1:]), "\n".join(rec1.splitlines()[1:])])
            if not p0 or not p1:
                continue
            cap_k = runner.forward_one(ids, capture_k_layers=layers)["captured_k"]
            for l in layers:
                dl = cap_k[l][p1].mean(axis=0) - cap_k[l][p0].mean(axis=0)
                for kvh in range(runner.n_kv_heads):
                    diffs[(l, kvh)].append(dl[kvh])
    return {k: np.mean(v, axis=0).astype(np.float32) for k, v in diffs.items() if v}


def verify_sufficiency_and_cross_swap(runner: Qwen3Runner, fetchers: list[tuple[int, int]],
                                      B_named: np.ndarray, holdout_pats: list[dict], smoke: bool = False) -> dict:
    """Verify Core-4 Fetcher sufficiency vs 10 random nulls AND 4-way age<->bmi zero-SVD cross-swap."""
    nL, nH = runner.n_layers, runner.n_heads
    core4 = fetchers[:4]
    bar_lo = min(l for l, _ in fetchers[:min(32, len(fetchers))])
    late_zone = [(l, h) for l in range(bar_lo, nL) for h in range(nH)]

    k_vals = sorted(set([0, 1, 2, 4, 8, min(16, len(fetchers)), len(fetchers)]))
    suf_rows: dict[int, list] = {k: [] for k in k_vals}
    n_rc = 3 if smoke else 10
    rand_cores = sample_layer_matched_heads(core4, nH, n_rc, base_seed=3201)
    rc_rows: list[list] = [[] for _ in range(n_rc)]

    for idx_p, pat in enumerate(holdout_pats[:(3 if smoke else 24)]):
        order = "person_first" if idx_p % 2 == 0 else "own_first"
        q_own = "person" if idx_p % 4 < 2 else "own"
        fld = "diab" if idx_p % 2 == 0 else "age"
        pr, body, _, tgt, oth = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
        ids, [ctx_pos] = runner.encode_chat_with_spans(pr, [body], assistant_prefix="The value is ")
        q_pos = list(range(ctx_pos[-1] + 1, len(ids)))
        t_t = runner.tok.encode(tgt.split()[0], add_special_tokens=False)[0]
        t_o = runner.tok.encode(oth.split()[0], add_special_tokens=False)[0]
        for k in k_vals:
            keep = set(fetchers[:k])
            ab = make_bar_dict([lh for lh in late_zone if lh not in keep], q_pos, ctx_pos)
            lg = runner.forward_one(ids, attn_bias=ab)["logits"]
            suf_rows[k].append((float(lg[t_t] - lg[t_o]), float(lg[t_t] > lg[t_o])))
        for si, rset in enumerate(rand_cores):
            ab = make_bar_dict([lh for lh in late_zone if lh not in set(rset)], q_pos, ctx_pos)
            lg = runner.forward_one(ids, attn_bias=ab)["logits"]
            rc_rows[si].append((float(lg[t_t] - lg[t_o]), float(lg[t_t] > lg[t_o])))

    core4_med = float(np.median([x[0] for x in suf_rows[4]]))
    rc_meds = [round(float(np.median([x[0] for x in rs])), 2) for rs in rc_rows]

    # Zero-SVD 4-way cross-swap on patients with 4 distinct leading digits
    distinct = [
        p for p in holdout_pats
        if len({p["false_fields"]["age"][0], p["own_fields"]["age"][0],
                p["false_fields"]["bmi"][0], p["own_fields"]["bmi"][0]}) == 4
    ][:(3 if smoke else 12)]
    keep_all = set(fetchers)
    non_fetch = [lh for lh in late_zone if lh not in keep_all]
    q_norms = np.linalg.norm(B_named[:, 0, :], axis=-1, keepdims=True)
    rng_q = np.random.default_rng(7701)
    c_hits = {k: [] for k in ("clean", "swap_slot", "swap_field", "swap_both", "rand_q")}
    for pat in distinct:
        for order in ("person_first", "own_first"):
            pr, body, _, _, _ = build_ckd_lookup_prompt(pat, order=order, query_owner="person", field_code="age")
            ids, [ctx_pos] = runner.encode_chat_with_spans(pr, [body], assistant_prefix="The value is ")
            ab = make_bar_dict(non_fetch, list(range(ctx_pos[-1] + 1, len(ids))), ctx_pos)
            s0f, s1f = (pat["false_fields"], pat["own_fields"]) if order == "person_first" else (pat["own_fields"], pat["false_fields"])
            ctoks = {
                (0, "age"): runner.tok.encode(s0f["age"].split()[0], add_special_tokens=False)[0],
                (1, "age"): runner.tok.encode(s1f["age"].split()[0], add_special_tokens=False)[0],
                (0, "bmi"): runner.tok.encode(s0f["bmi"].split()[0], add_special_tokens=False)[0],
                (1, "bmi"): runner.tok.encode(s1f["bmi"].split()[0], add_special_tokens=False)[0],
            }
            nat = 0 if order == "person_first" else 1
            for cname, slot, fidx, fstr in [
                ("clean", nat, 2, "age"), ("swap_slot", 1 - nat, 2, "age"),
                ("swap_field", nat, 3, "bmi"), ("swap_both", 1 - nat, 3, "bmi"),
            ]:
                q_hat = B_named[:, 0, :] + (1.0 if slot == 0 else -1.0) * B_named[:, 1, :] + B_named[:, fidx, :]
                q_rep: dict[int, list] = {}
                for i_h, (li, hi) in enumerate(fetchers):
                    q_rep.setdefault(li, []).append((hi, torch.from_numpy(q_hat[i_h])))
                lg = runner.forward_one(ids, attn_bias=ab, q_replace=q_rep)["logits"]
                c_hits[cname].append(float(max(ctoks.values(), key=lambda t: float(lg[t])) == ctoks[(slot, fstr)]))
            for _ in range(1 if smoke else 4):
                R = rng_q.standard_normal(B_named[:, 0, :].shape).astype(np.float32)
                R = R * (q_norms / (np.linalg.norm(R, axis=-1, keepdims=True) + 1e-8))
                q_rep_r: dict[int, list] = {}
                for i_h, (li, hi) in enumerate(fetchers):
                    q_rep_r.setdefault(li, []).append((hi, torch.from_numpy(R[i_h])))
                lg = runner.forward_one(ids, attn_bias=ab, q_replace=q_rep_r)["logits"]
                c_hits["rand_q"].append(float(max(ctoks.values(), key=lambda t: float(lg[t])) == ctoks[(1 - nat, "bmi")]))

    return dict(
        sufficiency={str(k): dict(acc=round(float(np.mean([x[1] for x in v])), 4),
                                  med_margin=round(float(np.median([x[0] for x in v])), 2)) for k, v in suf_rows.items()},
        rand_core4_meds=rc_meds,
        core4_beats_random=f"{sum(core4_med > r for r in rc_meds)}/{n_rc}",
        cross_swap_4way={k: round(float(np.mean(v)), 4) for k, v in c_hits.items()},
    )


def sweep_stage4_mlps(runner: Qwen3Runner, holdout_pats: list[dict], smoke: bool = False) -> dict:
    """Single-layer sweep of the final 4 MLPs isolating the opposing Brake vs Amplifier MLPs."""
    nL = runner.n_layers
    pats = holdout_pats[:(4 if smoke else 24)]
    t_yes = runner.tok.encode("Yes", add_special_tokens=False)[0]
    t_no = runner.tok.encode("No", add_special_tokens=False)[0]

    lk_ids, lk_tt, lk_to, pr_ids, ch_ids = [], [], [], [], []
    for pat in pats:
        pr, _, _, tgt, oth = build_ckd_lookup_prompt(pat, order="person_first", query_owner="person", field_code="diab")
        lk_ids.append(runner.encode_chat(pr, assistant_prefix="The value is "))
        lk_tt.append(runner.tok.encode(tgt.split()[0], add_special_tokens=False)[0])
        lk_to.append(runner.tok.encode(oth.split()[0], add_special_tokens=False)[0])
        pr_ids.append(runner.encode_chat(build_ckd_prob_prompt(pat, regime="false", labelled=False, order="person_first")[0],
                                         assistant_prefix='{"probability": 0.'))
        ch_ids.append(runner.encode_chat(build_ckd_choice_prompt(pat, regime="false", labelled=False, order="person_first")[0]))

    def eval_mlp(layers: list[int], alpha: float) -> dict:
        ms = (layers, alpha, True) if layers and alpha != 1.0 else None
        l_lk = runner.batch_next_logits(lk_ids, mlp_scale=ms)
        l_pr = runner.batch_next_logits(pr_ids, mlp_scale=ms)
        l_ch = runner.batch_next_logits(ch_ids, mlp_scale=ms)
        return dict(
            lookup_med=round(float(np.median([float(lg[tt] - lg[to]) for lg, tt, to in zip(l_lk, lk_tt, lk_to)])), 2),
            digit_entropy=round(float(np.mean([runner.expected_prob_from_logits(lg)[1] for lg in l_pr])), 4),
            choice_abs_margin=round(float(np.mean([abs(float(lg[t_yes] - lg[t_no])) for lg in l_ch])), 2),
        )

    out = {"native": eval_mlp([], 1.0)}
    groups = [(f"L{l}", [l]) for l in range(max(0, nL - 4), nL)] + [(f"L{nL-2}-{nL-1}", [nL - 2, nL - 1])]
    for name, ls in groups:
        out[name] = {str(a): eval_mlp(ls, a) for a in (0.0, 2.0)}
    return out


def run_discovery(runner: Qwen3Runner, fit_pats: list[dict], holdout_pats: list[dict],
                  out_dir: Path, tag: str, smoke: bool = False) -> dict:
    """Full zero-prior discovery & fitting pipeline; writes named_registers.npz, slot_vec.pt, discovery.json."""
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    nL, nH = runner.n_layers, runner.n_heads
    stage3_lo, stage3_hi, stage4_lo = int(nL * 0.58), int(nL * 0.90), int(nL * 0.85)
    max_k = min(60, max(16, int(round(0.015 * nL * nH))))

    s12 = scan_stage1_and_stage2(runner)
    ranked_f = discover_fetchers_attn(runner, fit_pats, min_layer=stage3_lo, max_layer=stage3_hi, max_k=max_k, smoke=smoke)
    ranked_d = discover_decoders_dla(runner, fit_pats, min_layer=stage4_lo, max_k=10, smoke=smoke)
    fetchers = [(r["layer"], r["head"]) for r in ranked_f]

    regs = fit_named_registers(runner, fetchers, fit_pats, smoke=smoke)
    np.savez_compressed(
        out_dir / f"named_registers_{tag}.npz",
        fetchers=np.array(fetchers, dtype=np.int32),
        B_named=regs["B_named"], q_place=regs["q_place"], q_fdiff_matched=regs["q_fdiff_matched"],
    )
    slot_vec = fit_slot_vec(runner, fit_pats, smoke=smoke)
    torch.save(slot_vec, out_dir / f"slot_vec_{tag}.pt")

    core_ver = verify_sufficiency_and_cross_swap(runner, fetchers, regs["B_named"], holdout_pats, smoke=smoke)
    mlp_sw = sweep_stage4_mlps(runner, holdout_pats, smoke=smoke)

    hw_disc = dict(
        tag=tag, n_layers=nL, n_heads=nH, n_kv_heads=runner.n_kv_heads,
        index_layers=(int(nL * 0.18), int(nL * 0.55)), late_layers=(nL // 2, nL),
        align_heads=[(l, h) for l, h, _ in s12["top_align"][:3]],
        wall_heads=[(l, h) for l, h, _ in s12["top_wall"][:3]],
        deref_heads=[(l, h) for l, h, _ in s12["top_deref"][:4]],
        fetch_core=fetchers[:4], fetch_full=fetchers,
        lookup64=fetchers[:min(64, len(fetchers))],
        decode_heads=[(r["layer"], r["head"]) for r in ranked_d[:6]],
    )
    res = dict(
        tag=tag, stage1_2_scan=s12, ranked_fetchers=ranked_f, ranked_decoders_dla=ranked_d,
        core_verification=core_ver, stage4_mlp_sweep=mlp_sw, hw_discovered=hw_disc,
        elapsed_sec=round(time.time() - t0, 1),
    )
    (out_dir / f"discovery_{tag}.json").write_text(json.dumps(res, indent=2))
    return res
