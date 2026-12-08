"""Unified CLI entrypoint for reproducing all 8B, 14B, and 32B circuit experiments.

Examples:
  python -m circuit.cli --model qwen3_32b --stages all --out runs/circuit
  python -m circuit.cli --model qwen3_14b --stages discover,proofs,prefix --smoke
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import numpy as np
import torch

from circuit.causal_proofs import run_killer_tests, run_universality
from datasets.datasets import build_nhanes_splits, load_bigtom_60, load_role_swap_rows
from circuit.discover import run_discovery
from circuit.interventions import run_block_b, run_block_c, run_block_d, run_block_e, run_block_f
from circuit.prefix_swap import capture_token_matrices, run_prefix_swaps
from circuit.program import HW_SPECS, Qwen3Transcription
from circuit.runner import Qwen3Runner

ALL_STAGES = ("discover", "block_b", "block_c", "block_d", "block_e", "block_f", "proofs", "universality", "prefix", "matrices")


def _load_artifacts(out_dir: Path, tag: str, hw: dict):
    npz_p = out_dir / f"named_registers_{tag}.npz"
    sv_p = out_dir / f"slot_vec_{tag}.pt"
    if not npz_p.exists():
        raise FileNotFoundError(f"Missing {npz_p} — include `discover` in --stages first.")
    npz = np.load(npz_p)
    fetchers = [tuple(map(int, x)) for x in npz["fetchers"]]
    B_named = npz["B_named"].astype(np.float32)
    q_place = npz["q_place"].astype(np.float32)
    q_fdiff = npz["q_fdiff_matched"].astype(np.float32)
    slot_vec = torch.load(sv_p, map_location="cpu", weights_only=False) if sv_p.exists() else {}
    disc_p = out_dir / f"discovery_{tag}.json"
    if disc_p.exists():
        hw = {**hw, **json.loads(disc_p.read_text()).get("hw_discovered", {})}
    return hw, fetchers, B_named, q_place, q_fdiff, slot_vec


def main():
    ap = argparse.ArgumentParser(description="Run unified Qwen3 circuit experiments (8B / 14B / 32B).")
    ap.add_argument("--model", choices=list(HW_SPECS.keys()), default="qwen3_8b")
    ap.add_argument("--repo", default=None, help="Override HuggingFace model ID or local path")
    ap.add_argument("--stages", default="all", help=f"Comma-separated subset of {','.join(ALL_STAGES)} or 'all'")
    ap.add_argument("--out", type=Path, default=Path("runs/circuit"))
    ap.add_argument("--params", type=Path, default=None, help="Optional re-fitted params.json")
    ap.add_argument("--bigtom", type=Path, default=None, help="Optional path to bigtom.csv or bigtom_60.json")
    ap.add_argument("--smoke", action="store_true", help="Fast minimal sanity pass")
    ap.add_argument("--offload-early-mlps", action="store_true")
    ap.add_argument("--local-files-only", action="store_true")
    ap.add_argument("--batch-size", type=int, default=None)
    args = ap.parse_args()

    stages = list(ALL_STAGES) if args.stages == "all" else [s.strip() for s in args.stages.split(",") if s.strip()]
    hw = dict(HW_SPECS[args.model])
    repo = args.repo or hw["repo"]
    out_dir = args.out / (f"{args.model}_smoke" if args.smoke else args.model)
    out_dir.mkdir(parents=True, exist_ok=True)

    fit_pats, holdout_pats = build_nhanes_splits()
    bigtom = load_bigtom_60(args.bigtom) if (args.bigtom and args.bigtom.exists()) else None
    role_swap = load_role_swap_rows()
    prog = Qwen3Transcription.load(args.params) if args.params else Qwen3Transcription()

    runner = Qwen3Runner(
        repo, offload_early_mlps=args.offload_early_mlps, local_files_only=args.local_files_only,
        batch_size=args.batch_size or (16 if args.model == "qwen3_32b" else None),
    )

    if "discover" in stages:
        run_discovery(runner, fit_pats, holdout_pats, out_dir, args.model, smoke=args.smoke)

    needs_art = any(s in stages for s in ("block_b", "block_c", "block_d", "block_e", "block_f", "proofs", "universality", "prefix", "matrices"))
    if needs_art:
        hw, fetchers, B_named, q_place, q_fdiff, slot_vec = _load_artifacts(out_dir, args.model, hw)

    def save(name: str, obj: dict):
        p = out_dir / f"{name}_{args.model}.json"
        p.write_text(json.dumps(obj, indent=2))
        print(f"[SAVED] {p}", flush=True)

    if "block_b" in stages:
        save("block_b", run_block_b(runner, hw, holdout_pats, smoke=args.smoke))
    if "block_c" in stages:
        save("block_c", run_block_c(runner, hw, holdout_pats, slot_vec, smoke=args.smoke))
    if "block_d" in stages:
        save("block_d", run_block_d(runner, fetchers, q_place, q_fdiff, bigtom, smoke=args.smoke))
    if "block_e" in stages:
        save("block_e", run_block_e(runner, holdout_pats, slot_vec, smoke=args.smoke))
    if "block_f" in stages:
        save("block_f", run_block_f(runner, hw, holdout_pats, role_swap, smoke=args.smoke))
    if "proofs" in stages:
        save("killer_tests", run_killer_tests(runner, fetchers, q_place, fit_pats, holdout_pats, smoke=args.smoke))
    if "universality" in stages:
        save("universality", run_universality(runner, fetchers, q_place, hw["align_heads"], holdout_pats, bigtom, smoke=args.smoke))
    if "prefix" in stages:
        save("prefix_swap", run_prefix_swaps(runner, prog, fetchers, B_named, slot_vec, hw["index_layers"], holdout_pats, smoke=args.smoke))
    if "matrices" in stages:
        save("token_matrices", capture_token_matrices(runner, hw, fetchers, q_place))


if __name__ == "__main__":
    main()
