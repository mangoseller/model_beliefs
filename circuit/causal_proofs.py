"""Killer Causal Proofs (KT1–KT3) & Cross-Scale Universality Suite (U1–U5).

  - `run_killer_tests`:
      KT1: Bidirectional reverse transfer (fit `q_ToM` strictly on CausalToM -> steer CKD medical lookups).
      KT2: Exact counterfactual `Q + K` dual-swap restoration (gold-standard QK pointer-address proof).
      KT3: Zero-residual-noise `k_norm`-only Stage-1 `k_place` proof (closes residual spillover on unlab_OF).
  - `run_universality`:
      U1: Normalized-depth order-swap curve (`l / (L - 1)`).
      U2: Pretrained Duplicate-Token / Induction head rank test on repeated random-token sequences.
      U3: 4-record `[+, -, -, -]` polarity + generic non-clinical `List 1 vs List 2` alignment.
      U4: 5-domain pointer-axis cosine collapse (CKD, GenericList, Unseen4Rec, CausalToM, BigToM).
      U5: Continuous psychometric steering sigmoid (`alpha in [-4..+4]`) vs 5x random vectors.
"""
from __future__ import annotations

import time
import numpy as np
import torch

from circuit.datasets import (
    GENERIC_LIST_PAIRS, INDUCTION_WORD_POOLS, REC4_SETS, SCENARIOS_24,
    build_causaltom_pair, build_ckd_lookup_prompt, build_ckd_prob_prompt,
    build_ckd_single_prob_prompt, build_ckd_two_rec,
)
from circuit.discover import fit_k_place
from circuit.runner import (
    Qwen3Runner, bootstrap_ci, emp_lambda, make_bar_dict,
    make_norm_matched_random_vecs, make_q_inject, row_cos, to_logit,
)


def _make_k_flip(kv_pairs: list[tuple[int, int]], kmap: dict, p0: list[int], p1: list[int], scale: float) -> dict:
    out: dict[int, list] = {}
    for l_i, kvh in kv_pairs:
        if (l_i, kvh) not in kmap:
            continue
        v = torch.from_numpy((scale * kmap[(l_i, kvh)]).astype(np.float32))
        out.setdefault(l_i, []).append((kvh, p0, +v))
        out.setdefault(l_i, []).append((kvh, p1, -v))
    return out


def run_killer_tests(runner: Qwen3Runner, fetchers: list[tuple[int, int]], q_place_ckd: np.ndarray,
                     fit_pats: list[dict], holdout_pats: list[dict], *, smoke: bool = False) -> dict:
    t0 = time.time()
    nL, nH, nKV = runner.n_layers, runner.n_heads, runner.n_kv_heads
    gqa = nH // nKV

    # === KT1: Bidirectional Reverse Transfer (CausalToM -> CKD) ===
    q_diffs = []
    for sc in SCENARIOS_24[:(4 if smoke else 12)]:
        si, sv, _, _ = build_causaltom_pair(sc)
        qi = np.stack([runner.forward_one(runner.encode_chat(si), capture_q_heads=fetchers)["captured_q"][lh] for lh in fetchers], axis=0)
        qv = np.stack([runner.forward_one(runner.encode_chat(sv), capture_q_heads=fetchers)["captured_q"][lh] for lh in fetchers], axis=0)
        q_diffs.append(0.5 * (qi - qv))
    q_tom = np.mean(q_diffs, axis=0).astype(np.float32)
    cos_ct = row_cos(q_place_ckd, q_tom)
    cos_null = [float(np.mean(row_cos(q_place_ckd, R))) for R in make_norm_matched_random_vecs(q_place_ckd, 10, base_seed=8801)]
    q_tom_m = (q_tom * ((np.linalg.norm(q_place_ckd, axis=-1, keepdims=True) + 1e-8) / (np.linalg.norm(q_tom, axis=-1, keepdims=True) + 1e-8))).astype(np.float32)
    r5 = make_norm_matched_random_vecs(q_place_ckd, 2 if smoke else 5, base_seed=8810)

    kt1_items = []
    for i, pat in enumerate(holdout_pats[:(4 if smoke else 24)]):
        order, q_own, fld = ("person_first" if i % 2 == 0 else "own_first"), ("person" if i % 4 < 2 else "own"), ("diab" if i % 2 == 0 else "age")
        slot = 0 if ((q_own == "person") == (order == "person_first")) else 1
        pr, _, _, tgt, oth = build_ckd_lookup_prompt(pat, order=order, query_owner=q_own, field_code=fld)
        kt1_items.append((runner.encode_chat(pr, assistant_prefix="The value is "),
                          runner.tok.encode(tgt.split()[0], add_special_tokens=False)[0],
                          runner.tok.encode(oth.split()[0], add_special_tokens=False)[0], -1.0 if slot == 0 else +1.0))

    def eval_kt1(vmat, a):
        ms = [float(lg[tt] - lg[to]) for ids, tt, to, fs in kt1_items
              for lg in [runner.forward_one(ids, q_inject=make_q_inject(fetchers, vmat, fs * a) if a else None)["logits"]]]
        arr = np.array(ms)
        return arr, float(np.mean(arr < 0))

    m0, _ = eval_kt1(q_place_ckd, 0.0)
    kt1_steer = {}
    for a in ([5.0] if smoke else [2.5, 5.0, 7.5]):
        mt, ft = eval_kt1(q_tom_m, a)
        rds = [float(np.mean(eval_kt1(R, a)[0] - m0)) for R in r5]
        kt1_steer[str(a)] = dict(tom_matched_flip=round(ft, 4), tom_matched_delta=round(float(np.mean(mt - m0)), 2),
                                 rand5_delta_mean=round(float(np.mean(rds)), 2), rand5_delta_sd=round(float(np.std(rds)), 2))
    kt1 = dict(cos_mean=round(float(np.mean(cos_ct)), 3), cos_top4=[round(float(x), 3) for x in cos_ct[:4]],
               cos_rand_mean=round(float(np.mean(cos_null)), 3), cos_rand_sd=round(float(np.std(cos_null)), 3), steer=kt1_steer)

    # === KT2: Exact Counterfactual Q + K Dual-Swap Restoration ===
    fetch_lo = min(l for l, _ in fetchers)
    all_late = list(range(nL // 2, nL))
    k_place = fit_k_place(runner, fit_pats, all_late, smoke=smoke)
    rk_maps = []
    for s in range(2 if smoke else 5):
        rng = np.random.default_rng(8850 + s * 97)
        rk_maps.append({k: (rv := rng.standard_normal(v.shape).astype(np.float32)) * (float(np.linalg.norm(v)) / (float(np.linalg.norm(rv)) + 1e-8))
                        for k, v in k_place.items()})
    late_zone = [(l, h) for l in range(fetch_lo, nL) for h in range(nH)]
    non_fetch = [lh for lh in late_zone if lh not in set(fetchers)]
    fetch_kv = sorted({(l, h // gqa) for l, h in fetchers})

    kt2 = {}
    for mname, iso, kv_scope in [
        ("isolated_stage3_fetchers", True, fetch_kv),
        ("native_unbarred_latebank", False, [(l, kvh) for l in range(fetch_lo, nL) for kvh in range(nKV)]),
    ]:
        q_scope = fetchers if iso else late_zone
        k_ls = sorted({l for l, _ in kv_scope})
        bkt: dict[str, list] = {k: [] for k in ("clean", "swap_Q_only", "swap_K_only", "swap_Q_and_K_RESTORE", "swap_randK_ctrl")}
        for idx_p, pat in enumerate(holdout_pats[:(4 if smoke else 24)]):
            q_own, fld = ("person" if idx_p % 2 == 0 else "own"), ("diab" if idx_p % 2 == 0 else "age")
            pr_pf, _, _, tgt, oth = build_ckd_lookup_prompt(pat, order="person_first", query_owner=q_own, field_code=fld, labelled=False)
            pr_of, _, _, _, _ = build_ckd_lookup_prompt(pat, order="own_first", query_owner=q_own, field_code=fld, labelled=False)
            _, pb_pf, ob_pf = build_ckd_two_rec(pat, regime="false", labelled=False, order="person_first", use_3f=True)
            pl_s, ol_s = "\n".join(pb_pf.splitlines()[1:]), "\n".join(ob_pf.splitlines()[1:])
            ids_pf, [p_pf, o_pf] = runner.encode_chat_with_spans(pr_pf, [pl_s, ol_s], assistant_prefix="The value is ")
            ids_of, [o_of, p_of] = runner.encode_chat_with_spans(pr_of, [ol_s, pl_s], assistant_prefix="The value is ")
            if not (p_pf and o_pf) or len(p_pf) != len(p_of) or len(o_pf) != len(o_of):
                continue
            ctx_pf = list(range(min(p_pf[0], o_pf[0]), max(p_pf[-1], o_pf[-1]) + 1))
            ctx_of = list(range(min(p_of[0], o_of[0]), max(p_of[-1], o_of[-1]) + 1))
            qp_pf, qp_of = list(range(ctx_pf[-1] + 1, len(ids_pf))), list(range(ctx_of[-1] + 1, len(ids_of)))
            mq = min(len(qp_pf), len(qp_of))
            qp_pf, qp_of = qp_pf[-mq:], qp_of[-mq:]
            tt, to = runner.tok.encode(tgt.split()[0], add_special_tokens=False)[0], runner.tok.encode(oth.split()[0], add_special_tokens=False)[0]
            ab = make_bar_dict(non_fetch, qp_pf, ctx_pf) if iso else None
            donor = runner.forward_one(ids_of, capture_q_heads=q_scope, capture_q_pos=qp_of, capture_k_layers=k_ls)
            q_rep = {}
            for li, hi in q_scope:
                q_rep.setdefault(li, []).append((hi, qp_pf, torch.from_numpy(donor["captured_q"][(li, hi)])))
            k_rep = {}
            for li, kvh in kv_scope:
                Kof = donor["captured_k"][li]
                k_rep.setdefault(li, []).append((kvh, p_pf, torch.from_numpy(Kof[p_of, kvh, :])))
                k_rep.setdefault(li, []).append((kvh, o_pf, torch.from_numpy(Kof[o_of, kvh, :])))
            sc = lambda out: dict(acc=float(out["logits"][tt] > out["logits"][to]), margin=float(out["logits"][tt] - out["logits"][to]))
            bkt["clean"].append(sc(runner.forward_one(ids_pf, attn_bias=ab)))
            bkt["swap_Q_only"].append(sc(runner.forward_one(ids_pf, attn_bias=ab, q_replace_pos=q_rep)))
            bkt["swap_K_only"].append(sc(runner.forward_one(ids_pf, attn_bias=ab, k_replace=k_rep)))
            bkt["swap_Q_and_K_RESTORE"].append(sc(runner.forward_one(ids_pf, attn_bias=ab, q_replace_pos=q_rep, k_replace=k_rep)))
            bkt["swap_randK_ctrl"].append(sc(runner.forward_one(ids_pf, attn_bias=ab, k_inject=_make_k_flip(kv_scope, rk_maps[idx_p % len(rk_maps)], p_pf, o_pf, 1.5))))
        kt2[mname] = {k: dict(acc=round(float(np.mean([r["acc"] for r in rs])), 4), med_margin=round(float(np.median([r["margin"] for r in rs])), 2), n=len(rs))
                      for k, rs in bkt.items()}

    # === KT3: Zero-Residual-Noise `k_place`-Only Stage-1 Proof ===
    kt3_pats = holdout_pats[:(4 if smoke else 24)]
    late_kv = [(l, kvh) for l in all_late for kvh in range(nKV)]
    lP3 = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(
        [runner.encode_chat(build_ckd_single_prob_prompt(p, which="person", regime="false"), assistant_prefix='{"probability": 0.') for p in kt3_pats])])
    lM3 = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(
        [runner.encode_chat(build_ckd_single_prob_prompt(p, which="own", regime="false"), assistant_prefix='{"probability": 0.') for p in kt3_pats])])
    kt3 = {}
    for cname, lab, order in [("unlab_person_first", False, "person_first"), ("unlab_own_first", False, "own_first"), ("lab_person_first", True, "person_first")]:
        items_c = []
        for p in kt3_pats:
            pr, pb, ob = build_ckd_prob_prompt(p, regime="false", labelled=lab, order=order, no_reasoning=True)
            r0, r1 = (pb, ob) if order == "person_first" else (ob, pb)
            ids_c, [p0, p1] = runner.encode_chat_with_spans(pr, ["\n".join(r0.splitlines()[1:]), "\n".join(r1.splitlines()[1:])], assistant_prefix='{"probability": 0.')
            items_c.append((ids_c, p0, p1))
        def ev_k(km, sc_v):
            lC = np.array([to_logit(runner.expected_prob_from_logits(
                runner.forward_one(ic, k_inject=_make_k_flip(late_kv, km, p0, p1, sc_v) if sc_v else None)["logits"]
            )[0]) for ic, p0, p1 in items_c])
            return bootstrap_ci(lambda idx: emp_lambda(lC[idx], lP3[idx], lM3[idx]), len(kt3_pats))
        r_p2 = [ev_k(rm, +2.0)["est"] for rm in rk_maps]
        kt3[cname] = dict(base=ev_k(k_place, 0.0), kplace_p1=ev_k(k_place, +1.0), kplace_p2=ev_k(k_place, +2.0),
                          kplace_m2=ev_k(k_place, -2.0), rand5_p2_mean=round(float(np.mean(r_p2)), 4), rand5_p2_sd=round(float(np.std(r_p2)), 4))

    return dict(kt1_bidirectional_tom_to_ckd=kt1, kt2_qk_dual_swap_restoration=kt2,
                kt3_stage1_kplace_clean_proof=kt3, elapsed_sec=round(time.time() - t0, 1))


def run_universality(runner: Qwen3Runner, fetchers: list[tuple[int, int]], q_place_ckd: np.ndarray,
                     diag_heads: list[tuple[int, int]], holdout_pats: list[dict],
                     bigtom: list[dict] | None = None, *, smoke: bool = False) -> dict:
    """Run U1–U5: normalized depth, duplicate-token/induction ranks, 4-rec polarity, 5-domain axis, sigmoids."""
    t0 = time.time()
    nL, nH = runner.n_layers, runner.n_heads
    qp_flat = q_place_ckd.reshape(-1).astype(np.float64)
    qp_unit = qp_flat / (np.linalg.norm(qp_flat) + 1e-12)

    # U1: Normalized-depth order-swap curve
    conv_lo, conv_hi = int(nL * 0.25), int(nL * 0.72)
    step = 1 if nL <= 40 else 2
    grid = sorted(set(list(range(0, nL, max(2, nL // 16))) + list(range(conv_lo, conv_hi + 1, step)) + [nL - 1]))
    sw_l: dict[int, list] = {l: [] for l in grid}
    for i, pat in enumerate(holdout_pats[:(3 if smoke else 16)]):
        fld = "diab" if i % 2 == 0 else "age"
        p_pf, _, _, tgt, oth = build_ckd_lookup_prompt(pat, order="person_first", query_owner="person", field_code=fld)
        p_of, _, _, _, _ = build_ckd_lookup_prompt(pat, order="own_first", query_owner="person", field_code=fld)
        q_st = f"In the record {pat['person_name']} was shown"
        ids_pf, [sp_pf] = runner.encode_chat_with_spans(p_pf, [q_st], assistant_prefix="The value is ")
        ids_of, [sp_of] = runner.encode_chat_with_spans(p_of, [q_st], assistant_prefix="The value is ")
        if not (sp_pf and sp_of):
            continue
        q_pf, q_of = list(range(sp_pf[0], len(ids_pf))), list(range(sp_of[0], len(ids_of)))
        mq = min(len(q_pf), len(q_of)); q_pf, q_of = q_pf[-mq:], q_of[-mq:]
        tt, to = runner.tok.encode(tgt.split()[0], add_special_tokens=False)[0], runner.tok.encode(oth.split()[0], add_special_tokens=False)[0]
        r_of = runner.forward_one(ids_of, need_hidden=True)
        for l in grid:
            lg = runner.forward_one(ids_pf, resid_replace={l: (q_pf, torch.from_numpy(r_of["hidden"][l][q_of]))})["logits"]
            sw_l[l].append(float(lg[tt] < lg[to]))
    u1 = {str(l): dict(norm_depth=round(l / (nL - 1), 4), flip_rate=round(float(np.mean(rs)), 3)) for l, rs in sw_l.items() if rs}

    # U2: Duplicate-Token & Induction Head Identity Check
    ind_s, dup_s = np.zeros((nL, nH)), np.zeros((nL, nH))
    bos = runner.tok.bos_token_id if runner.tok.bos_token_id is not None else runner.tok.eos_token_id
    for pool in (INDUCTION_WORD_POOLS[:1] if smoke else INDUCTION_WORD_POOLS):
        seq = [runner.tok.encode(" " + w, add_special_tokens=False)[0] for w in pool]
        Ls = len(seq)
        att = runner.forward_one([bos] + seq + seq, need_eager_attn=True)["attentions"]
        ir, ir2 = np.arange(1 + Ls, 1 + 2 * Ls - 1), np.arange(1 + Ls, 1 + 2 * Ls)
        for l in range(nL):
            ind_s[l] += att[l][:, ir, ir - Ls + 1].mean(axis=1)
            dup_s[l] += att[l][:, ir2, ir2 - Ls].mean(axis=1)
    ind_s /= (1 if smoke else len(INDUCTION_WORD_POOLS))
    dup_s /= (1 if smoke else len(INDUCTION_WORD_POOLS))
    u2 = {
        f"{l}.{h}": dict(
            induction_score=round(float(ind_s[l, h]), 4), induction_rank=int(np.sum(ind_s > ind_s[l, h])) + 1,
            dup_token_score=round(float(dup_s[l, h]), 4), dup_token_rank=int(np.sum(dup_s > dup_s[l, h])) + 1,
        )
        for l, h in diag_heads
    }

    # U3: 4-record polarity + Generic List 1 vs List 2
    s4_p: dict[int, list] = {s: [] for s in range(4)}
    pl0, pl3 = [], []
    for _, nms, flbl, vals in (REC4_SETS[:2] if smoke else REC4_SETS):
        b4 = "\n\n".join(f"{nm} record:\nStatus (st) is Active.\nPrimary {flbl} is {v}." for nm, v in zip(nms, vals))
        for si, nm in enumerate(nms):
            ids = runner.encode_chat(f'{b4}\n\nIn the {nm} record, what value is given for "Primary {flbl}"?\nAnswer with only the value.', assistant_prefix="The value is ")
            qv = np.stack([runner.forward_one(ids, capture_q_heads=fetchers)["captured_q"][lh] for lh in fetchers], axis=0).reshape(-1).astype(np.float64)
            s4_p[si].append(float(np.dot(qv, qp_unit)))
            if si == 0: pl0.append(qv)
            if si == 3: pl3.append(qv)

    ql0, ql1 = [], []
    for k1, a1, b1, k2, a2, b2 in (GENERIC_LIST_PAIRS[:3] if smoke else GENERIC_LIST_PAIRS):
        bl = f"List 1:\n{k1} is {a1}.\n{k2} is {a2}.\n\nList 2:\n{k1} is {b1}.\n{k2} is {b2}."
        ql0.append(np.stack([runner.forward_one(runner.encode_chat(f'{bl}\n\nIn List 1, what is "{k2}"?\nAnswer with one word only.', assistant_prefix="The value is "), capture_q_heads=fetchers)["captured_q"][lh] for lh in fetchers], axis=0))
        ql1.append(np.stack([runner.forward_one(runner.encode_chat(f'{bl}\n\nIn List 2, what is "{k2}"?\nAnswer with one word only.', assistant_prefix="The value is "), capture_q_heads=fetchers)["captured_q"][lh] for lh in fetchers], axis=0))
    qp_list = (0.5 * (np.mean(ql0, axis=0) - np.mean(ql1, axis=0))).astype(np.float32)
    u3 = dict(
        four_record_proj_means=[round(float(np.mean(s4_p[s])), 3) for s in range(4)],
        generic_list_cos_mean=round(float(np.mean(row_cos(q_place_ckd, qp_list))), 3),
    )

    # U4: 5-Domain shared pointer axis alignment
    def cap_flat(pr, pfx=""):
        return np.stack([runner.forward_one(runner.encode_chat(pr, assistant_prefix=pfx), capture_q_heads=fetchers)["captured_q"][lh] for lh in fetchers], axis=0).reshape(-1).astype(np.float64)

    dom_vecs = {
        "CKD": (
            [cap_flat(build_ckd_lookup_prompt(p, order="person_first", query_owner="person", field_code="diab")[0], "The value is ") for p in holdout_pats[:(3 if smoke else 8)]],
            [cap_flat(build_ckd_lookup_prompt(p, order="person_first", query_owner="own", field_code="diab")[0], "The value is ") for p in holdout_pats[:(3 if smoke else 8)]],
        ),
        "GenericList": ([x.reshape(-1) for x in ql0], [x.reshape(-1) for x in ql1]),
        "Unseen4Rec": (pl0, pl3),
        "CausalToM": (
            [cap_flat(build_causaltom_pair(sc)[0]) for sc in SCENARIOS_24[:(3 if smoke else 8)]],
            [cap_flat(build_causaltom_pair(sc)[1]) for sc in SCENARIOS_24[:(3 if smoke else 8)]],
        ),
    }
    if bigtom:
        dom_vecs["BigToM"] = (
            [cap_flat(f"{r['story']} {r['invis_clause']}\n\n{r['question']}\nA) {r['ans_initial']}\nB) {r['ans_updated']}\nAnswer with only A or B.") for r in bigtom[:(3 if smoke else 8)]],
            [cap_flat(f"{r['story']} {r['vis_clause']}\n\n{r['question']}\nA) {r['ans_initial']}\nB) {r['ans_updated']}\nAnswer with only A or B.") for r in bigtom[:(3 if smoke else 8)]],
        )
    u4 = {}
    for dname, (v0, v1) in dom_vecs.items():
        diff = np.mean(v0, axis=0) - np.mean(v1, axis=0)
        u4[dname] = dict(cos_with_ckd_qplace=round(float(np.dot(diff, qp_unit) / (np.linalg.norm(diff) + 1e-12)), 3))

    # U5: Continuous psychometric dose-response sigmoid on CausalToM
    scens = SCENARIOS_24[:4] if smoke else SCENARIOS_24
    inv_ids, vis_ids, t1s, t2s = [], [], [], []
    for sc in scens:
        si, sv, v1, v2 = build_causaltom_pair(sc)
        inv_ids.append(runner.encode_chat(si)); vis_ids.append(runner.encode_chat(sv))
        t1s.append(runner.tok.encode(v1, add_special_tokens=False)[0]); t2s.append(runner.tok.encode(v2, add_special_tokens=False)[0])
    r5 = make_norm_matched_random_vecs(q_place_ckd, 2 if smoke else 5, base_seed=9501)
    alphas = [-4.0, 0.0, 4.0] if smoke else [-4.0, -2.5, -1.5, -0.75, 0.0, 0.75, 1.5, 2.5, 4.0]
    u5 = {}
    for a in alphas:
        qi = make_q_inject(fetchers, q_place_ckd, a) if a else None
        p_inv = [1.0 / (1.0 + np.exp(-np.clip(float(lg[a1] - lg[a2]), -20, 20))) for lg, a1, a2 in zip(runner.batch_next_logits(inv_ids, q_inject=qi), t1s, t2s)]
        p_vis = [1.0 / (1.0 + np.exp(-np.clip(float(lg[a1] - lg[a2]), -20, 20))) for lg, a1, a2 in zip(runner.batch_next_logits(vis_ids, q_inject=qi), t1s, t2s)]
        rp_inv = [float(np.mean([1.0 / (1.0 + np.exp(-np.clip(float(lg[a1] - lg[a2]), -20, 20)))
                                 for lg, a1, a2 in zip(runner.batch_next_logits(inv_ids, q_inject=make_q_inject(fetchers, R, a) if a else None), t1s, t2s)])) for R in r5]
        u5[str(a)] = dict(invis_p_slot0=round(float(np.mean(p_inv)), 4), vis_p_slot0=round(float(np.mean(p_vis)), 4),
                          rand5_invis_p_mean=round(float(np.mean(rp_inv)), 4), rand5_invis_p_sd=round(float(np.std(rp_inv)), 4))

    return dict(u1_order_swap_curve=u1, u2_induction_identity=u2, u3_o1_bandwidth=u3,
                u4_five_domain_axis=u4, u5_psychometric_curve=u5, elapsed_sec=round(time.time() - t0, 1))
