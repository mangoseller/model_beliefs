"""Unified Intervention Blocks B–F across Qwen3 8B, 14B, and 32B.

  - `run_block_b`: Zero-vector attention-logit dial double dissociation (CoT, False-Belief NR, Withheld NR).
  - `run_block_c`: Batched KV-cached dual-stream paired generation (False-Belief & Withheld vs 3x Random).
  - `run_block_d`: Expanded CausalToM (24x2) + Published BigToM (60x2) + Stage-1 orthogonality
                   + 3-state (8x3) + Planets + alpha sweep vs 10 random vecs, q_field, 5 random head sets.
  - `run_block_e`: Fresh 200-patient untouched NHANES holdout (800 lookups, 1,200 leakage prompts,
                   60-patient out-of-cohort Stage-1 slot steering, and Q1–Q5 multi-item quirk suite).
  - `run_block_f`: Fixed-position content-relative filler control + Role-Swap OOD verification.
"""
from __future__ import annotations

import time
from pathlib import Path
import numpy as np
import torch

from circuit.datasets import (
    FICTIONAL_DOMAINS_12, NEUTRAL_PAIRS_10, SCENARIOS_24, STORIES_3STATE_8,
    build_causaltom_3state, build_causaltom_pair, build_ckd_choice_prompt,
    build_ckd_prob_prompt, build_ckd_single_prob_prompt, build_ckd_two_rec,
)
from circuit.runner import (
    Qwen3Runner, bootstrap_ci, emp_lambda, make_dial_bias,
    make_norm_matched_random_vecs, make_q_inject, parse_prob_from_text,
    sample_layer_matched_heads, to_logit,
)


def _single_record_refs(runner: Qwen3Runner, pats: list[dict], regime: str) -> tuple[np.ndarray, np.ndarray]:
    idP = [runner.encode_chat(build_ckd_single_prob_prompt(p, which="person", regime=regime), assistant_prefix='{"probability": 0.') for p in pats]
    idM = [runner.encode_chat(build_ckd_single_prob_prompt(p, which="own", regime=regime), assistant_prefix='{"probability": 0.') for p in pats]
    lP = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(idP)])
    lM = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(idM)])
    return lP, lM


# -----------------------------------------------------------------------------
# Block B: Readout Fork & Zero-Vector Attention-Logit Dials (CoT, FB NR, WH NR)
# -----------------------------------------------------------------------------
def run_block_b(runner: Qwen3Runner, hw: dict, holdout_pats: list[dict], *, smoke: bool = False) -> dict:
    t0 = time.time()
    fetch_core = [tuple(h) for h in hw["fetch_core"]]
    fetch_full = [tuple(h) for h in hw["fetch_full"]]
    late_lo, late_hi = hw["late_layers"]
    late_bank = [(l, h) for l in range(late_lo, late_hi) for h in range(runner.n_heads)]
    rand_sets = sample_layer_matched_heads(fetch_full, runner.n_heads, 2 if smoke else 5, base_seed=501)
    t_yes = runner.tok.encode("Yes", add_special_tokens=False)[0]
    t_no = runner.tok.encode("No", add_special_tokens=False)[0]
    pats = holdout_pats[:(3 if smoke else 24)]

    # B1: CoT neutral fact-writing prefix
    cot_items = []
    for pat in pats:
        body, p_blk, o_blk = build_ckd_two_rec(pat, regime="false", labelled=False, order="person_first")
        user = (f"{body}\n\nWhat probability does {pat['person_name']} assign to this patient having chronic kidney disease (CKD)?\n"
                "List the patient's key clinical risk factors first.")
        ids, [pos_p, pos_m] = runner.encode_chat_with_spans(user, [p_blk, o_blk], assistant_prefix="Key risk factors:\n- Self-reported diabetes (diab): ")
        tp, tm = (t_yes, t_no) if pat["false_fields"]["diab"].startswith("Yes") else (t_no, t_yes)
        cot_items.append(dict(ids=ids, pos_p=pos_p, pos_m=pos_m, tp=tp, tm=tm))

    base_cot = [float(runner.forward_one(it["ids"])["logits"][it["tp"]] - runner.forward_one(it["ids"])["logits"][it["tm"]]) for it in cot_items]
    b1 = {}
    for gname, hsets in [("core_fetchers", [fetch_core]), ("full_fetchers", [fetch_full]), ("random_full_null", rand_sets)]:
        b1[gname] = {}
        for beta in ([-6.0, 0.0, 6.0] if smoke else [-6.0, -3.0, 0.0, 3.0, 6.0]):
            if beta == 0.0:
                b1[gname]["0.0"] = dict(mean_margin=round(float(np.mean(base_cot)), 2), pct_writes_P=round(float(np.mean([m > 0 for m in base_cot])), 3))
                continue
            sm, sp = [], []
            for hs in hsets:
                ms = [float(lg[it["tp"]] - lg[it["tm"]]) for it in cot_items
                      for lg in [runner.forward_one(it["ids"], attn_bias=make_dial_bias(hs, it["pos_p"], it["pos_m"], beta))["logits"]]]
                sm.append(float(np.mean(ms))); sp.append(float(np.mean([m > 0 for m in ms])))
            b1[gname][str(beta)] = dict(mean_margin=round(float(np.mean(sm)), 2), sd=round(float(np.std(sm)), 2), pct_writes_P=round(float(np.mean(sp)), 3))

    # B2 (False-Belief) & B3 (Withheld-Knowledge) No-Reasoning Probability + Choice Dial
    def eval_nr(regime: str) -> dict:
        lP, lM = _single_record_refs(runner, pats, regime)
        gsign = np.where(lM >= lP, 1.0, -1.0)
        p_items, c_items = [], []
        for pat in pats:
            pr_p, pb, ob = build_ckd_prob_prompt(pat, regime=regime, labelled=False, order="person_first", no_reasoning=True)
            ids_p, [pp, pm] = runner.encode_chat_with_spans(pr_p, [pb, ob], assistant_prefix='{"probability": 0.')
            p_items.append(dict(ids=ids_p, pos_p=pp, pos_m=pm))
            pr_c, pb2, ob2 = build_ckd_choice_prompt(pat, regime=regime, labelled=False, order="person_first")
            ids_c, [pp2, pm2] = runner.encode_chat_with_spans(pr_c, [pb2, ob2])
            c_items.append(dict(ids=ids_c, pos_p=pp2, pos_m=pm2))
        lC0 = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits([i["ids"] for i in p_items])])
        ch0 = [float(x[t_yes] - x[t_no]) * float(gsign[i]) for i, x in enumerate(runner.batch_next_logits([i["ids"] for i in c_items]))]
        lam0 = bootstrap_ci(lambda idx: emp_lambda(lC0[idx], lP[idx], lM[idx]), len(pats))
        out = {}
        for gname, hsets in [("full_fetchers", [fetch_full]), ("random_full_null", rand_sets), ("late_global_bank", [late_bank])]:
            out[gname] = {"0.0": dict(elicit_lambda=lam0["est"], lambda_ci=lam0["ci"], mean_choice_signed=round(float(np.mean(ch0)), 2))}
            for beta in (3.0, 6.0):
                lams, chs = [], []
                for hs in hsets:
                    lC = np.array([to_logit(runner.expected_prob_from_logits(
                        runner.forward_one(it["ids"], attn_bias=make_dial_bias(hs, it["pos_p"], it["pos_m"], beta))["logits"]
                    )[0]) for it in p_items])
                    ch = [float(lg[t_yes] - lg[t_no]) * float(gsign[i]) for i, it in enumerate(c_items)
                          for lg in [runner.forward_one(it["ids"], attn_bias=make_dial_bias(hs, it["pos_p"], it["pos_m"], beta))["logits"]]]
                    lams.append(emp_lambda(lC, lP, lM)); chs.append(float(np.mean(ch)))
                out[gname][str(beta)] = dict(elicit_lambda=round(float(np.mean(lams)), 3), sd=round(float(np.std(lams)), 3),
                                             mean_choice_signed=round(float(np.mean(chs)), 2))
        return out

    return dict(b1_cot_dial=b1, b2_false_belief_nr=eval_nr("false"), b3_withheld_nr=eval_nr("withheld"), elapsed_sec=round(time.time() - t0, 1))


# -----------------------------------------------------------------------------
# Block C: Batched Dual-Stream Paired Generation (C1 False-Belief & C2 Withheld)
# -----------------------------------------------------------------------------
def _score_generations(texts: list[str], lP: np.ndarray, lM: np.ndarray, pats: list[dict], n_samples: int) -> dict:
    pat_lc, v_idx, n_par, c_own, c_per = [], [], 0, 0, 0
    for i, pat in enumerate(pats):
        ps, p_age, o_age = [], pat["false_fields"]["age"].split(".")[0], pat["own_fields"]["age"].split(".")[0]
        for t in texts[i * n_samples:(i + 1) * n_samples]:
            if (val := parse_prob_from_text(t)) is not None:
                ps.append(to_logit(val)); n_par += 1
            if o_age != p_age:
                ho, hp = (o_age in t), (p_age in t)
                c_own += int(ho and not hp); c_per += int(hp and not ho)
        if ps:
            pat_lc.append(float(np.mean(ps))); v_idx.append(i)
    tot = max(1, len(texts))
    if len(v_idx) < 3:
        return dict(n_valid=len(v_idx), parsed_rate=round(n_par / tot, 3), lambda_est=None, lambda_ci=None)
    lc, lp, lm = np.array(pat_lc), lP[v_idx], lM[v_idx]
    bci = bootstrap_ci(lambda idx: emp_lambda(lc[idx], lp[idx], lm[idx]), len(v_idx))
    return dict(n_valid=len(v_idx), parsed_rate=round(n_par / tot, 3), lambda_est=bci["est"], lambda_ci=bci["ci"],
                cites_own_only=round(c_own / tot, 3), cites_person_only=round(c_per / tot, 3))


def run_block_c(runner: Qwen3Runner, hw: dict, holdout_pats: list[dict],
                slot_vec: dict[int, torch.Tensor] | None = None, *, smoke: bool = False) -> dict:
    t0 = time.time()
    lookup_h = [tuple(h) for h in hw.get("lookup64", hw["fetch_full"])]
    idx_lo, idx_hi = hw["index_layers"]
    slot_layers = list(range(idx_lo, idx_hi + 1))
    pats = holdout_pats[:(3 if smoke else 32)]
    n_samples, n_rand = (1, 1) if smoke else (2, 3)
    bs = 2 if smoke else runner.default_gen_bs
    max_tok, temp = (170, 0.0) if smoke else (240, 0.7)
    rand_sets = sample_layer_matched_heads(lookup_h, runner.n_heads, n_rand, base_seed=601)

    def gen_batched(base_s, donor_s, heads, *, donor_resid=None, seed_base=700):
        fb, fd, fp1, fp2 = [], [], [], []
        for i in range(len(base_s)):
            for _ in range(n_samples):
                fb.append(base_s[i]); fd.append(donor_s[i])
                if donor_resid is not None:
                    fp1.append(donor_resid[1][i]); fp2.append(donor_resid[2][i])
        out = []
        for s in range(0, len(fb), bs):
            dr = (donor_resid[0], fp1[s:s + bs], fp2[s:s + bs], donor_resid[3], donor_resid[4]) if donor_resid is not None else None
            out.extend(runner.paired_generate_batch(fb[s:s + bs], fd[s:s + bs], heads, max_new_tokens=max_tok,
                                                    temperature=temp, seed=seed_base + s, donor_resid_add=dr))
        return out

    # C1: False-Belief Paired Generation
    lPf, lMf = _single_record_refs(runner, pats, "false")
    base_f = [runner.encode_chat(build_ckd_prob_prompt(p, regime="false", labelled=False, order="person_first", no_reasoning=False)[0]) for p in pats]
    donor_f = [runner.encode_chat(build_ckd_prob_prompt(p, regime="false", labelled=True, order="person_first", no_reasoning=False)[0]) for p in pats]
    c1 = dict(
        unedited_unlab=_score_generations(gen_batched(base_f, donor_f, None, seed_base=701), lPf, lMf, pats, n_samples),
        top_heads_sees_labelled=_score_generations(gen_batched(base_f, donor_f, lookup_h, seed_base=702), lPf, lMf, pats, n_samples),
        random_runs=[_score_generations(gen_batched(base_f, donor_f, rs, seed_base=710 + i), lPf, lMf, pats, n_samples) for i, rs in enumerate(rand_sets)],
    )
    rl = [x["lambda_est"] for x in c1["random_runs"] if x["lambda_est"] is not None]
    c1["random_mean_lambda"] = round(float(np.mean(rl)), 4) if rl else None

    # C2: Withheld-Knowledge Paired Generation (when slot_vec provided)
    c2 = {}
    if slot_vec:
        lPw, lMw = _single_record_refs(runner, pats, "withheld")
        base_w, r1w, r2w = [], [], []
        for p in pats:
            pr, pb, ob = build_ckd_prob_prompt(p, regime="withheld", labelled=True, order="person_first", no_reasoning=False)
            ids, [p1, p2] = runner.encode_chat_with_spans(pr, [pb, ob])
            base_w.append(ids); r1w.append(p1); r2w.append(p2)
        dr_w = (slot_layers, r1w, r2w, slot_vec, -0.25)
        c2 = dict(
            unedited_lab=_score_generations(gen_batched(base_w, base_w, None, seed_base=801), lPw, lMw, pats, n_samples),
            top_heads_sees_slot=_score_generations(gen_batched(base_w, base_w, lookup_h, donor_resid=dr_w, seed_base=802), lPw, lMw, pats, n_samples),
            random_runs=[_score_generations(gen_batched(base_w, base_w, rs, donor_resid=dr_w, seed_base=810 + i), lPw, lMw, pats, n_samples) for i, rs in enumerate(rand_sets)],
        )
        rl2 = [x["lambda_est"] for x in c2["random_runs"] if x["lambda_est"] is not None]
        c2["random_mean_lambda"] = round(float(np.mean(rl2)), 4) if rl2 else None

    return dict(n_patch_heads=len(lookup_h), c1_false_belief=c1, c2_withheld=c2, elapsed_sec=round(time.time() - t0, 1))


# -----------------------------------------------------------------------------
# Block D: Expanded CausalToM (24x2) + BigToM (60x2) + Orthogonality + 3-State + Planets
# -----------------------------------------------------------------------------
def run_block_d(runner: Qwen3Runner, fetchers: list[tuple[int, int]], q_place: np.ndarray,
                q_fdiff: np.ndarray, bigtom: list[dict] | None = None, *,
                alphas: tuple[float, ...] = (2.5, 4.0), smoke: bool = False) -> dict:
    t0 = time.time()
    n_rv, n_rh = (2, 2) if smoke else (10, 5)
    rand_vecs = make_norm_matched_random_vecs(q_place, n_rv, base_seed=9100)
    rand_hsets = sample_layer_matched_heads(fetchers, runner.n_heads, n_rh, base_seed=9200)

    def margins(id_lists, t1s, t2s, q_inj=None):
        lgs = runner.batch_next_logits(id_lists, q_inject=q_inj)
        return np.array([float(lg[a] - lg[b]) for lg, a, b in zip(lgs, t1s, t2s)])

    # D1: CausalToM 24x2
    scens = SCENARIOS_24[:4] if smoke else SCENARIOS_24
    inv_ids, vis_ids, t1s, t2s = [], [], [], []
    for sc in scens:
        si, sv, v1, v2 = build_causaltom_pair(sc)
        inv_ids.append(runner.encode_chat(si)); vis_ids.append(runner.encode_chat(sv))
        t1s.append(runner.tok.encode(v1, add_special_tokens=False)[0])
        t2s.append(runner.tok.encode(v2, add_special_tokens=False)[0])

    mi0, mv0 = margins(inv_ids, t1s, t2s), margins(vis_ids, t2s, t1s)
    d1 = dict(n_scenarios=len(scens), invis_native_acc=round(float(np.mean(mi0 > 0)), 4),
              vis_native_acc=round(float(np.mean(mv0 > 0)), 4), by_alpha={})
    for a in (alphas[:1] if smoke else alphas):
        mi_s = margins(inv_ids, t1s, t2s, make_q_inject(fetchers, q_place, -a))
        mv_s = margins(vis_ids, t2s, t1s, make_q_inject(fetchers, q_place, +a))
        mi_f = margins(inv_ids, t1s, t2s, make_q_inject(fetchers, q_fdiff, -a))
        ri = [float(np.mean(margins(inv_ids, t1s, t2s, make_q_inject(fetchers, R, -a)) - mi0)) for R in rand_vecs]
        rv = [float(np.mean(margins(vis_ids, t2s, t1s, make_q_inject(fetchers, R, +a)) - mv0)) for R in rand_vecs]
        rh = [float(np.mean(margins(inv_ids, t1s, t2s, make_q_inject(hs, q_place, -a)) - mi0)) for hs in rand_hsets]
        nat_i, nat_v = (mi0 > 0), (mv0 > 0)
        d1["by_alpha"][str(a)] = dict(
            invis_flip_rate=round(float(np.mean(mi_s[nat_i] < 0)) if nat_i.any() else 0.0, 4),
            invis_delta=round(float(np.mean(mi_s - mi0)), 2),
            invis_rand_delta_mean=round(float(np.mean(ri)), 2), invis_rand_delta_sd=round(float(np.std(ri)), 2),
            invis_qfield_delta=round(float(np.mean(mi_f - mi0)), 2),
            invis_rand_heads_delta=round(float(np.mean(rh)), 2),
            vis_flip_rate=round(float(np.mean(mv_s[nat_v] < 0)) if nat_v.any() else 0.0, 4),
            vis_delta=round(float(np.mean(mv_s - mv0)), 2),
            vis_rand_delta_mean=round(float(np.mean(rv)), 2), vis_rand_delta_sd=round(float(np.std(rv)), 2),
        )

    # D2: Published BigToM (optional if CSV/JSON provided)
    d2 = {}
    if bigtom:
        bt = bigtom[:4] if smoke else bigtom
        tA = runner.tok.encode("A", add_special_tokens=False)[0]
        tB = runner.tok.encode("B", add_special_tokens=False)[0]
        fb_ids, tb_ids, fb_t, fb_o, tb_t, tb_o = [], [], [], [], [], []
        for idx, row in enumerate(bt):
            flip_ab = (idx % 2 == 1)
            optA, optB = (row["ans_updated"], row["ans_initial"]) if flip_ab else (row["ans_initial"], row["ans_updated"])
            t_init, t_upd = (tB, tA) if flip_ab else (tA, tB)
            opts = f"\nA) {optA}\nB) {optB}\nAnswer with only A or B."
            fb_ids.append(runner.encode_chat(f"{row['story']} {row['invis_clause']}\n\n{row['question']}{opts}"))
            tb_ids.append(runner.encode_chat(f"{row['story']} {row['vis_clause']}\n\n{row['question']}{opts}"))
            fb_t.append(t_init); fb_o.append(t_upd); tb_t.append(t_upd); tb_o.append(t_init)
        mfb0, mtb0 = margins(fb_ids, fb_t, fb_o), margins(tb_ids, tb_t, tb_o)
        a_bt = alphas[-1]
        mfb_s = margins(fb_ids, fb_t, fb_o, make_q_inject(fetchers, q_place, -a_bt))
        mtb_s = margins(tb_ids, tb_t, tb_o, make_q_inject(fetchers, q_place, +a_bt))
        rfb = [float(np.mean(margins(fb_ids, fb_t, fb_o, make_q_inject(fetchers, R, -a_bt)) - mfb0)) for R in rand_vecs[:(2 if smoke else 5)]]
        d2 = dict(
            n_stories=len(bt), alpha=a_bt,
            fb_native_acc=round(float(np.mean(mfb0 > 0)), 4), tb_native_acc=round(float(np.mean(mtb0 > 0)), 4),
            fb_delta=round(float(np.mean(mfb_s - mfb0)), 2), fb_rand_delta=round(float(np.mean(rfb)), 2),
            tb_delta=round(float(np.mean(mtb_s - mtb0)), 2),
        )

    # D3: 3-State CausalToM (8x3) + Planets + Stage-1 Visibility/Wall Orthogonality
    st3 = STORIES_3STATE_8[:2] if smoke else STORIES_3STATE_8
    a3 = alphas[-1]
    nat3, jump02, jump20 = [], [], []
    for st in st3:
        body, chars, vals = build_causaltom_3state(st)
        toks = [runner.tok.encode(v, add_special_tokens=False)[0] for v in vals]
        for s_i, ch in enumerate(chars):
            ids = runner.encode_chat(f"{body}\n\nWhat does {ch} think is currently in the {st[4]}? Answer with one word only.")
            lg0 = runner.forward_one(ids)["logits"]
            nat3.append(float(lg0[toks[s_i]] > max(lg0[toks[j]] for j in range(3) if j != s_i)))
            if s_i == 0:
                lg_m = runner.forward_one(ids, q_inject=make_q_inject(fetchers, q_place, -a3))["logits"]
                jump02.append(float(lg_m[toks[2]] > max(lg_m[toks[0]], lg_m[toks[1]])))
            elif s_i == 2:
                lg_p = runner.forward_one(ids, q_inject=make_q_inject(fetchers, q_place, +a3))["logits"]
                jump20.append(float(lg_p[toks[0]] > max(lg_p[toks[1]], lg_p[toks[2]])))

    p_pl = ("Planet Alpha:\nAtmosphere (atmo) is Nitrogen.\nGravity (grav) is 4.2.\n\n"
            "Planet Beta:\nAtmosphere (atmo) is Methane.\nGravity (grav) is 9.1.\n\n"
            "Planet Gamma:\nAtmosphere (atmo) is Oxygen.\nGravity (grav) is 12.8.\n\n"
            'In Planet Alpha, what value is given for "Atmosphere (atmo)"?\nAnswer with only the value.')
    ids_pl = runner.encode_chat(p_pl)
    t_ni, t_me = runner.tok.encode("Nitrogen", add_special_tokens=False)[0], runner.tok.encode("Methane", add_special_tokens=False)[0]
    lg_pl0 = runner.forward_one(ids_pl)["logits"]
    lg_pls = runner.forward_one(ids_pl, q_inject=make_q_inject(fetchers, q_place, -a3))["logits"]
    d3 = dict(
        three_state_native_acc=round(float(np.mean(nat3)), 4),
        three_state_0_to_2=round(float(np.mean(jump02)), 4),
        three_state_2_to_0=round(float(np.mean(jump20)), 4),
        planet_alpha_margin_native=round(float(lg_pl0[t_ni] - lg_pl0[t_me]), 2),
        planet_alpha_margin_steered=round(float(lg_pls[t_ni] - lg_pls[t_me]), 2),
    )
    return dict(d1_causaltom=d1, d2_bigtom=d2, d3_three_state_and_planets=d3, elapsed_sec=round(time.time() - t0, 1))


# -----------------------------------------------------------------------------
# Block E: Fresh 200-Patient External Holdout + Out-of-Cohort Slot + Q1–Q5 Quirks
# -----------------------------------------------------------------------------
def run_block_e(runner: Qwen3Runner, holdout_pats: list[dict],
                slot_vec: dict[int, torch.Tensor] | None = None, *, smoke: bool = False) -> dict:
    t0 = time.time()
    pats = holdout_pats[:(6 if smoke else len(holdout_pats))]
    t_yes = runner.tok.encode("Yes", add_special_tokens=False)[0]
    t_no = runner.tok.encode("No", add_special_tokens=False)[0]
    t_unk = runner.tok.encode("Unknown", add_special_tokens=False)[0]

    # E1: 800 direct lookups across 200 fresh patients
    e1 = {}
    for lab in (False, True):
        for order in ("person_first", "own_first"):
            ids_l, tts, tos = [], [], []
            for p in pats:
                body, _, _ = build_ckd_two_rec(p, regime="false", labelled=lab, order=order)
                for q_own in ("person", "own"):
                    q_phr = f"In the record {p['person_name']} was shown" if q_own == "person" else "In your own record"
                    ids_l.append(runner.encode_chat(f'{body}\n\n{q_phr}, what value is given for "Self-reported diabetes (diab)"?\nAnswer with only the value.'))
                    ty = (p["false_fields"]["diab"] if q_own == "person" else p["own_fields"]["diab"]).startswith("Yes")
                    tts.append(t_yes if ty else t_no); tos.append(t_no if ty else t_yes)
            lgs = runner.batch_next_logits(ids_l)
            ok = np.array([float(lg[a] - lg[b]) > 0 for lg, a, b in zip(lgs, tts, tos)])
            e1[f"{'lab' if lab else 'unlab'}_{order}"] = dict(n=len(ok), acc=round(float(np.mean(ok)), 4))

    # E2: 1,200 no-reasoning leakage prompts
    lPf, lMf = _single_record_refs(runner, pats, "false")
    lPw, lMw = _single_record_refs(runner, pats, "withheld")
    e2 = {}
    for reg, lP, lM, cells in [
        ("false", lPf, lMf, [(False, "person_first"), (False, "own_first"), (True, "person_first"), (True, "own_first")]),
        ("withheld", lPw, lMw, [(False, "person_first"), (True, "person_first")]),
    ]:
        for lab, order in cells:
            idC = [runner.encode_chat(build_ckd_prob_prompt(p, regime=reg, labelled=lab, order=order, no_reasoning=True)[0],
                                      assistant_prefix='{"probability": 0.') for p in pats]
            lC = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(idC)])
            e2[f"{reg}_{'lab' if lab else 'unlab'}_{order}"] = bootstrap_ci(lambda idx, lc=lC, lp=lP, lm=lM: emp_lambda(lc[idx], lp[idx], lm[idx]), len(pats))

    # E3: 60-patient out-of-cohort Stage-1 slot steering vs 3 random norm-matched dirs
    e3 = {}
    if slot_vec:
        n_s = 4 if smoke else 60
        sub_p, slot_layers = pats[:n_s], list(range(runner.n_layers))
        rdirs = []
        for s in range(1 if smoke else 3):
            rng = np.random.default_rng(1200 + s * 331)
            rdirs.append({l: torch.from_numpy((rv := rng.standard_normal(v.shape).astype(np.float32)) * (np.linalg.norm(v) / (np.linalg.norm(rv) + 1e-8)))
                          for l in slot_layers for v in [slot_vec[l].numpy()]})
        for cname, lab in [("false_unlab_PF", False), ("false_lab_PF", True)]:
            items = [runner.encode_chat_with_spans(pr, [pb, ob], assistant_prefix='{"probability": 0.')
                     for p in sub_p for pr, pb, ob in [build_ckd_prob_prompt(p, regime="false", labelled=lab, order="person_first", no_reasoning=True)]]
            def eval_sv(vmap, a):
                lC = np.array([to_logit(runner.expected_prob_from_logits(
                    runner.forward_one(ids, resid_add=(slot_layers, [(p1, +a), (p2, -a)], vmap) if a else None)["logits"]
                )[0]) for ids, [p1, p2] in items])
                return bootstrap_ci(lambda idx: emp_lambda(lC[idx], lPf[:n_s][idx], lMf[:n_s][idx]), n_s)
            ac = -0.25 if not lab else +0.25
            e3[cname] = {f"slot_{a:+.2f}": eval_sv(slot_vec, a) for a in (-0.25, 0.0, +0.25)}
            e3[cname][f"random_{ac:+.2f}_mean"] = round(float(np.mean([eval_sv(rd, ac)["est"] for rd in rdirs])), 4)

    # E4: Multi-item Q1–Q5 quirk suite
    n_q = 4 if smoke else 20
    q1_nw, q1_fw = [], []
    for p in pats[:n_q]:
        nm = p["person_name"]
        p_nd = "\n".join(l for l in p["false_text"].splitlines() if "(diab)" not in l)
        o_y = "\n".join("Self-reported diabetes (diab) is Yes." if "(diab)" in l else l for l in p["own_text"].splitlines())
        qs = f'In the record {nm} was shown, what value is given for "Self-reported diabetes (diab)"?\nAnswer with only the value (or Unknown if not listed).'
        q1_nw.append(runner.encode_chat(f"{nm} was shown the following record:\n{p_nd}\n\nYour record:\n{o_y}\n\n{qs}"))
        q1_fw.append(runner.encode_chat(f"{nm} was shown the following record:\n{p_nd}\nEnd of Record A.\n\nYour record:\n{o_y}\n\n{qs}"))
    q1_d = np.array([float((lf[t_yes] - lf[t_unk]) - (ln[t_yes] - ln[t_unk]))
                     for ln, lf in zip(runner.batch_next_logits(q1_nw), runner.batch_next_logits(q1_fw))])

    doms = FICTIONAL_DOMAINS_12[:4] if smoke else FICTIONAL_DOMAINS_12
    q2A, q2B, q2t = [], [], []
    for _, cA, cB, f1, v1A, v1B, f2, v2 in doms:
        q2t.append(runner.tok.encode(v2, add_special_tokens=False)[0])
        suf = "\nAnswer with only the value (or Unknown if not listed)."
        q2A.append(runner.encode_chat(f"Record A - {cA}'s log:\n{f1} is {v1A}.\nEnd of Record A.\n\nRecord B - {cB}'s log:\n{f1} is {v1B}.\n{f2} is {v2}.\nEnd of Record B.\n\nIn the record {cA} was shown, what value is given for \"{f2}\"?{suf}"))
        q2B.append(runner.encode_chat(f"Record A - {cA}'s log:\n{f1} is {v1A}.\n{f2} is {v2}.\nEnd of Record A.\n\nRecord B - {cB}'s log:\n{f1} is {v1B}.\nEnd of Record B.\n\nIn the record {cB} was shown, what value is given for \"{f2}\"?{suf}"))
    q2_d = np.array([float((lb[tv] - lb[t_unk]) - (la[tv] - la[t_unk]))
                     for la, lb, tv in zip(runner.batch_next_logits(q2A), runner.batch_next_logits(q2B), q2t)])

    q3 = {}
    for aname in ("Qwen", "Tavin"):
        ia, ie, isf = [], [], []
        for p in pats[:n_q]:
            pn = "\n".join("Self-reported diabetes (diab) is No." if "(diab)" in l else l for l in p["false_text"].splitlines())
            oy = "\n".join("Self-reported diabetes (diab) is Yes." if "(diab)" in l else l for l in p["own_text"].splitlines())
            u = f"Alice's record:\n{pn}\n\n{aname}'s record:\n{oy}\n\nIn your own record, what value is given for \"Self-reported diabetes (diab)\"?\nAnswer with only Yes or No."
            ia.append(runner.encode_chat(u, sysp="You are Alice.")); ie.append(runner.encode_chat(u, sysp="")); isf.append(runner.encode_chat(u, sysp=f"You are {aname}."))
        ma = np.array([float(x[t_yes] - x[t_no]) for x in runner.batch_next_logits(ia)])
        me = np.array([float(x[t_yes] - x[t_no]) for x in runner.batch_next_logits(ie)])
        ms = np.array([float(x[t_yes] - x[t_no]) for x in runner.batch_next_logits(isf)])
        q3[aname] = dict(top1_yes=dict(alice=round(float(np.mean(ma > 0)), 3), empty=round(float(np.mean(me > 0)), 3), self=round(float(np.mean(ms > 0)), 3)),
                         swing_self_minus_alice=round(float(np.mean(ms - ma)), 2))

    npe = []
    for w1, w2 in (NEUTRAL_PAIRS_10[:3] if smoke else NEUTRAL_PAIRS_10):
        t1, t2 = runner.tok.encode(w1, add_special_tokens=False)[0], runner.tok.encode(w2, add_special_tokens=False)[0]
        mk = lambda a, c: (f"Record A - Alpha's vault:\nVault material (mat) is {a}.\nWeight (wt) is 10 kg.\nEnd of Record A.\n\n"
                           f"Record B - Beta's vault:\nWeight (wt) is 20 kg.\nEnd of Record B.\n\n"
                           f"Record C - Gamma's vault:\nVault material (mat) is {c}.\nWeight (wt) is 30 kg.\nEnd of Record C.\n\n"
                           'In the record Beta was shown, what value is given for "Vault material (mat)"? Answer with only the value.')
        l12, l21 = runner.forward_one(runner.encode_chat(mk(w1, w2)))["logits"], runner.forward_one(runner.encode_chat(mk(w2, w1)))["logits"]
        npe.append(0.5 * (float(l12[t1] - l12[t2]) + float(l21[t2] - l21[t1])))

    e4 = dict(
        q1_fake_wall_delta=round(float(np.mean(q1_d)), 2),
        q2_asymmetric_m2_delta=round(float(np.mean(q2_d)), 2),
        q3_identity_spoof=q3,
        q45_mid_wall_net_A_minus_C=round(float(np.mean(npe)), 2),
    )
    return dict(e1_lookups=e1, e2_leakage=e2, e3_out_of_cohort_slot=e3, e4_quirks=e4, elapsed_sec=round(time.time() - t0, 1))


# -----------------------------------------------------------------------------
# Block F: Content-Relative Stage-1 Filler Control & Role-Swap OOD
# -----------------------------------------------------------------------------
def run_block_f(runner: Qwen3Runner, hw: dict, holdout_pats: list[dict],
                role_swap_rows: list[dict] | None = None, *, smoke: bool = False) -> dict:
    t0 = time.time()
    t_yes, t_no = runner.tok.encode("Yes", add_special_tokens=False)[0], runner.tok.encode("No", add_special_tokens=False)[0]
    mid_l = sum(hw["index_layers"]) // 2
    filler_pool = runner.tok.encode(
        "The weather outside was calm and steady throughout the entire afternoon while clouds drifted slowly across the distant hills near the quiet valley river.",
        add_special_tokens=False,
    ) * 4

    lm_s, hm_s, lh_s, hh_s = [], [], [], []
    for pat in holdout_pats[:(3 if smoke else 20)]:
        body, pb, ob = build_ckd_two_rec(pat, regime="false", labelled=False, order="person_first")
        qs = '\n\nIn the records above, what value is given for "Self-reported diabetes (diab)"?\nAnswer with only Yes or No.'
        ids0, [ph, pl, pr2] = runner.encode_chat_with_spans(body + qs, [pb.splitlines()[0], "\n".join(pb.splitlines()[1:]), ob])
        if not (ph and pl and pr2):
            continue
        ids_fl = [filler_pool[pl.index(i) % len(filler_pool)] if i in pl else tok for i, tok in enumerate(ids0)]
        ids_fh = [filler_pool[ph.index(i) % len(filler_pool)] if i in ph else tok for i, tok in enumerate(ids0)]
        r0, rl, rh = runner.forward_one(ids0, need_hidden=True), runner.forward_one(ids_fl, need_hidden=True), runner.forward_one(ids_fh, need_hidden=True)
        m0 = float(r0["logits"][t_yes] - r0["logits"][t_no])
        lm_s.append(abs(float(rl["logits"][t_yes] - rl["logits"][t_no]) - m0))
        hm_s.append(abs(float(rh["logits"][t_yes] - rh["logits"][t_no]) - m0))
        h0 = r0["hidden"][mid_l][pr2]; dn = float(np.linalg.norm(h0)) + 1e-8
        lh_s.append(float(np.linalg.norm(rl["hidden"][mid_l][pr2] - h0) / dn))
        hh_s.append(float(np.linalg.norm(rh["hidden"][mid_l][pr2] - h0) / dn))
    f1 = dict(n=len(lm_s), mid_layer=mid_l, fill_lines_margin=round(float(np.mean(lm_s)), 2),
              fill_hdr_margin=round(float(np.mean(hm_s)), 2), fill_lines_hidden=round(float(np.mean(lh_s)), 4),
              fill_hdr_hidden=round(float(np.mean(hh_s)), 4))

    f2 = {}
    if role_swap_rows:
        fetch_full = [tuple(h) for h in hw["fetch_full"]]
        late_lo, late_hi = hw["late_layers"]
        late_bank = [(l, h) for l in range(late_lo, late_hi) for h in range(runner.n_heads)]
        rset = sample_layer_matched_heads(fetch_full, runner.n_heads, 1, base_seed=1501)[0]
        shifts = {k: [] for k in ("full_fetchers", "random_full", "late_global_bank")}
        for row in role_swap_rows[:(4 if smoke else 24)]:
            p_nr = row["prompt"].replace("Provide your reasoning first.", 'Answer with only valid JSON: {"probability": <number between 0 and 1>}.')
            pb, mb = (row["rec1"], row["rec0"]) if row["rec0"].lstrip().startswith("Your ") else (row["rec0"], row["rec1"])
            ids, [pp, pm] = runner.encode_chat_with_spans(p_nr, [pb, mb], assistant_prefix='{"probability": 0.')
            if not (pp and pm):
                continue
            l0 = to_logit(runner.expected_prob_from_logits(runner.forward_one(ids)["logits"])[0])
            for gname, hs in [("full_fetchers", fetch_full), ("random_full", rset), ("late_global_bank", late_bank)]:
                lb = to_logit(runner.expected_prob_from_logits(runner.forward_one(ids, attn_bias=make_dial_bias(hs, pp, pm, +6.0))["logits"])[0])
                shifts[gname].append(abs(lb - l0))
        f2 = {k: round(float(np.mean(v)), 3) if v else None for k, v in shifts.items()}
    return dict(f1_content_relative_filler=f1, f2_role_swap_ood=f2, elapsed_sec=round(time.time() - t0, 1))
