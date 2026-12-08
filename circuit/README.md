# Circuit (`circuit/`)

Mechanistic discovery, causal verification, and functional transcription of Qwen3's 4-stage
record-lookup, belief-leakage, and lookback circuit across **Qwen3-8B (`36L×32H`)**,
**Qwen3-14B (`40L×40H`)**, and **Qwen3-32B (`64L×64H`)**.

Unlike `leakage/` (which measures behavioral curse-of-knowledge via vLLM generation and latent
belief fits), `circuit/` runs directly on HuggingFace Qwen3 weights with per-head activation hooks
(4D attention biases, `q_norm`/`k_norm` interventions, MLP scaling, and dual-stream paired
generation) to:

- Blindly discover the 4-stage hardware (`Stage 1` duplicate-token/wall heads, `Stage 2a` lexical
  DEREF, `Stage 3` Core Fetchers, `Stage 4` opposing Brake vs. Amplifier MLPs) and fit zero-SVD
  named query registers (`q_place`, `q_field`), `slot_vec`, and `k_place` strictly on fit patients.
- Run causal proofs (`KT1` reverse CausalToM → CKD transfer, `KT2` exact `Q+K` dual-swap
  restoration, `KT3` `k_norm`-only Stage-1 proof), cross-scale universality tests (`U1–U5`), and
  zero-leakage 200-patient NHANES / CausalToM / BigToM / role-swap interventions (`Blocks B–F`).
- Verify bidirectional `Program <-> Live Model` prefix-swap equivalence (`Dir A`, `Dir B1–B3`)
  against the self-contained imperative transcription (`Qwen3Transcription`).

## Quick Usage

```bash
# Full zero-prior discovery + verification suite for any scale (qwen3_8b | qwen3_14b | qwen3_32b)
python -m circuit.cli --model qwen3_32b --stages all --out runs/circuit

# Fast smoke pass
python -m circuit.cli --model qwen3_8b --stages discover,proofs,prefix --smoke

# Re-fit program scalar constants from behavioral beliefs parquet
python -m circuit.fit_program --beliefs runs/leakage/beliefs.parquet --fit-ids fit_ids.json --out circuit/params.json

# Fast offline CPU tests (program logic + live hooks on tiny random Qwen3)
python -m unittest tests.test_circuit
```
