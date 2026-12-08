# Unified Lookup, Belief-Leakage & Lookback Circuit (`circuit/`)

Minimal, self-contained implementation of the 4-stage record-lookup register machine, two-branch
readout fork, zero-prior hardware discovery, causal verification suite, and bidirectional
`Program <-> Model` prefix-swap tests across **Qwen3-8B (`36L×32H`)**, **Qwen3-14B (`40L×40H`)**,
and **Qwen3-32B (`64L×64H`)**.

## Modules

| Module | Purpose |
| :--- | :--- |
| `program.py` | Functional transcription (`Qwen3Transcription`), verified `HW_SPECS` (8B/14B/32B), and `DEFAULT_PARAMS`. |
| `fit_program.py` | Re-fits `program.py` scalar parameters (`clinical`, CoT & diffuse `leakage`, optional `e19`) strictly on fit patients. |
| `datasets.py` | Builds strictly disjoint NHANES splits (`fit_24`, `holdout_200`) from repo data + CausalToM, BigToM, Worlds & Q1–Q5 prompts. |
| `runner.py` | Unified `Qwen3Runner` (SDPA/eager, 4D per-head bias, `q_norm`/`k_norm`, MLP scaling, residual edits, dual-stream paired generation). |
| `discover.py` | Zero-prior Stage 1–4 hardware discovery, zero-SVD `named_registers`, `slot_vec`, `k_place`, Core-4 vs 10 nulls, 4-way cross-swap & Stage-4 Brake/Amp MLP sweep. |
| `interventions.py` | Blocks B (zero-vector dials), C (paired dual-stream generation), D (CausalToM + BigToM + 3-state + Planets), E (200-patient external holdout + Q1–Q5), F (filler + role-swap OOD). |
| `causal_proofs.py` | `KT1` (CausalToM → CKD reverse), `KT2` (`Q+K` dual-swap restoration), `KT3` (`k_norm`-only Stage 1), and `U1–U5` (normalized depth, dup-token/induction ranks, 4-rec polarity, 5-domain axis, sigmoids). |
| `prefix_swap.py` | Bidirectional `Program <-> Model` prefix-swap equivalence (`Dir A`, `Dir B1`, `Dir B2a/b/c`, `Dir B3`) + eager token-matrix capture. |
| `cli.py` | Single command-line runner for any scale (`qwen3_8b`, `qwen3_14b`, `qwen3_32b`). |

## Quick Usage

```bash
# 1. Run full zero-prior discovery + verification suite on any Qwen3 scale
python -m circuit.cli --model qwen3_32b --stages all --out runs/circuit

# 2. Fast smoke check (single GPU or --offload-early-mlps)
python -m circuit.cli --model qwen3_8b --stages discover,proofs,prefix --smoke

# 3. Re-fit program.py scalar constants from behavioral beliefs parquet
python -m circuit.fit_program --beliefs runs/second_order/beliefs.parquet --fit-ids fit_ids.json --out circuit/params.json

# 4. Run fast CPU unit tests (program logic + live HookSpec verification on tiny random Qwen3)
python -m unittest tests.test_circuit
```
