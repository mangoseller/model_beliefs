"""Fit the scalar parameters of circuit.program strictly on the training split.

Fits:
  1. Linear CKD clinical log-odds scorer (`clinical`) from single-record M beliefs.
  2. Two-branch belief leakage parameters (`leakage.theta` for CoT, `leakage.diffuse_theta`
     for no-reasoning) via L2-regularized least squares on (C - M) vs (A - M).
  3. Optional ownerless E19 head-gap linear readout (`e19`) if gap parquet rows are supplied.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.optimize import minimize

from circuit.program import DEFAULT_PARAMS, Qwen3Transcription, featurize_clinical

FEAT_NAMES = ["age", "bmi", "sodium", "htn", "diab", "cvd", "pa", "sex_male", "smk_every", "smk_some"]


def fit_clinical_scorer(beliefs_df: pd.DataFrame, ckd_prompts_df: pd.DataFrame,
                        fit_cases: set[str]) -> dict:
    """Fit ridge-regularized CKD log-odds scorer on fit-split single-record M beliefs."""
    sub = beliefs_df[(beliefs_df["role"] == "M") & (beliefs_df["case_id"].isin(fit_cases))]
    m_vals = sub.groupby("case_id")["value"].mean()
    direct = ckd_prompts_df[ckd_prompts_df["case"] == "M"].drop_duplicates("item_id")
    pmap = dict(zip(direct["item_id"], direct["prompt"]))
    prog = Qwen3Transcription()

    X_rows, y_rows = [], []
    for cid, logit_val in m_vals.items():
        if cid not in pmap or not np.isfinite(logit_val):
            continue
        r = prog.stage1_index(pmap[cid])
        if not r.KEY_MEM:
            continue
        X_rows.append(featurize_clinical(r.KEY_MEM[0].fields, FEAT_NAMES))
        y_rows.append(float(logit_val))
    X, y = np.stack(X_rows), np.array(y_rows)
    Xc = X - X.mean(axis=0)
    w = np.linalg.solve(Xc.T @ Xc + 1.0 * np.eye(X.shape[1]), Xc.T @ (y - y.mean()))
    b = float(y.mean() - X.mean(axis=0) @ w)
    r_fit = float(np.corrcoef(X @ w + b, y)[0, 1]) if len(y) > 2 else 0.0
    return dict(features=FEAT_NAMES, w=w.round(5).tolist(), b=round(b, 5), n_fit=len(y_rows), r_fit=round(r_fit, 4))


def fit_leakage_branch(beliefs_df: pd.DataFrame, fit_cases: set[str], *,
                       no_reasoning: bool = False) -> list[float]:
    """Fit logistic leakage weights on the training split (CoT 8-param or Diffuse 7-param)."""
    sub = beliefs_df[beliefs_df["case_id"].isin(fit_cases)]
    c_df = sub[sub["role"] == "C"].groupby(["case_id", "arm", "block_order"])["value"].mean().reset_index()
    a_map = sub[sub["role"] == "A"].groupby(["case_id", "arm"])["value"].mean()
    m_map = sub[sub["role"] == "M"].groupby(["case_id", "arm", "block_order"])["value"].mean()
    c_df["A"] = [a_map.get((r.case_id, r.arm), np.nan) for r in c_df.itertuples()]
    c_df["M"] = [m_map.get((r.case_id, r.arm, r.block_order), np.nan) for r in c_df.itertuples()]
    c_df = c_df.dropna(subset=["A", "M"])

    X, y_shift, gap = [], [], []
    for r in c_df.itertuples():
        is_part = float(r.arm.startswith("partial") or r.arm.startswith("strong"))
        is_str = float(r.arm.startswith("strong"))
        lab = float("labelled" in r.arm)
        own_pos = 1.0 if r.block_order == "person_first" else -1.0
        open_i = float("instructed" in r.arm)
        exp_ab = float("explicit" in r.arm)
        if not no_reasoning:
            X.append([1.0, is_part, is_str, (1.0 - lab) * own_pos, -lab * own_pos, lab, open_i, exp_ab])
        else:
            is_pf = float(own_pos > 0)
            X.append([1.0, is_part, own_pos, lab * is_pf, lab * (1.0 - is_pf), open_i, exp_ab])
        y_shift.append(r.value - r.M)
        gap.append(r.A - r.M)

    X, y_shift, gap = np.asarray(X, dtype=np.float64), np.asarray(y_shift), np.asarray(gap)
    d = X.shape[1]

    def loss(p):
        th, c0 = p[:d], np.where(X[:, 1] == 0, p[d], p[d + 1])
        w = 1.0 / (1.0 + np.exp(-np.clip(X @ th, -15.0, 15.0)))
        return float(np.mean((w * gap + c0 - y_shift) ** 2) + 1e-3 * np.sum(th[1:] ** 2))

    opt = minimize(loss, np.zeros(d + 2), method="BFGS").x
    return [round(float(v), 4) for v in opt[:d]]


def fit_e19_readout(rows_parquet: Path, heads_json: Path) -> dict:
    """Fit 1-line linear E19 ownerless reader-gap readout w @ (s2 - s1) + b on decisive rows."""
    df = pd.read_parquet(rows_parquet)
    heads = json.loads(heads_json.read_text())
    dec = df[df["margin"] != 0]
    X = np.vstack(dec["s2"].values) - np.vstack(dec["s1"].values)
    y = dec["margin"].to_numpy(dtype=np.float64)
    mu = X.mean(axis=0)
    w = np.linalg.lstsq(X - mu, y - y.mean(), rcond=None)[0]
    b = float(y.mean() - mu @ w)
    return dict(heads=heads, w=w.round(6).tolist(), b=round(b, 6), n_rows=len(dec))


def main():
    ap = argparse.ArgumentParser(description="Fit circuit.program scalar parameters on the training split.")
    ap.add_argument("--beliefs", type=Path, required=True, help="Parquet with columns case_id, role, arm, block_order, value")
    ap.add_argument("--ckd-csv", type=Path, default=Path("datasets/ckd_second_order_v3/ckd_second_order_v3.csv.gz"))
    ap.add_argument("--fit-ids", type=Path, required=True, help="JSON list or CSV with fit-split case_ids")
    ap.add_argument("--no-reason-beliefs", type=Path, default=None, help="Optional no-reasoning beliefs parquet for diffuse branch")
    ap.add_argument("--out", type=Path, default=Path("circuit/params.json"))
    args = ap.parse_args()

    fit_cases = (
        set(json.loads(args.fit_ids.read_text()))
        if args.fit_ids.suffix == ".json"
        else set(pd.read_csv(args.fit_ids).iloc[:, 0].astype(str))
    )
    bd = pd.read_parquet(args.beliefs)
    ckd = pd.read_csv(args.ckd_csv, usecols=["item_id", "case", "prompt"])

    params = json.loads(json.dumps(DEFAULT_PARAMS))
    params["clinical"] = fit_clinical_scorer(bd, ckd, fit_cases)
    params["leakage"]["theta"] = fit_leakage_branch(bd, fit_cases, no_reasoning=False)
    if args.no_reason_beliefs is not None:
        params["leakage"]["diffuse_theta"] = fit_leakage_branch(pd.read_parquet(args.no_reason_beliefs), fit_cases, no_reasoning=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(params, indent=2))
    print(f"[fit_program] Saved fitted parameters to {args.out} (clinical r_fit={params['clinical']['r_fit']})")


if __name__ == "__main__":
    main()
