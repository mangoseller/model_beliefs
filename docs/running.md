# Running

## Everything in one command

On a Linux machine with an NVIDIA GPU (48 GB fits Qwen3 14B in bf16; 24 GB is enough
for 8B alone) and about 120 GB of free disk:

```bash
bash run_experiment.sh --smoke                                    # 20 CKD cases, 3 samples, short fits
nohup bash run_experiment.sh > run.out 2>&1 &                     # behavioral leakage run
bash run_experiment.sh --circuit --models qwen3_8b qwen3_14b      # behavioral + unified circuit suite
bash run_experiment.sh --circuit-only --model qwen3_32b --stages all  # circuit suite only (8B/14B/32B)
bash run_experiment.sh --run-id <run_id>                          # resume; cached responses are never regenerated
CPU_ONLY=1 bash run_experiment.sh --models synthetic --smoke      # the same pipeline without a GPU
```

`run_experiment.sh` installs the pinned environment (`requirements/lock-cuda.txt`) and
the Claude Code and Codex CLIs. It then runs `leakage/runner.py` (or `circuit/cli.py` under `--circuit-only`), whose stages are:

| Stage | What it does |
|---|---|
| `fetch_data` | Verifies and loads the bundled experiment datasets |
| `fetch_models` | Downloads each model and pins its snapshot hash in the run's config |
| `checks` | Unit tests (`leakage` + `circuit`), CKD validator, GPU and disk |
| `tune` | Keeps the fastest vLLM configuration that passes parse and truncation checks for every dataset and answer type |
| `generate` | Every condition, run, sample and follow-up, with a progress bar. Each model's fits start in the background as soon as its generation ends |
| `activations` | Residual-stream activations (every layer) for the probability answers |
| `fits` | Waits for the background latent fits |
| `analyze` | `leakage.curse` (estimates, checks, tables, `RESULTS.md`) |
| `circuit` | Optional (`--circuit`): runs `circuit.cli` across selected Qwen3 scales (8B/14B/32B) |
| `report` | `RUN_REPORT.md` and `record/`: every constant, the estimator, usage, example prompts |
| `package` | `runs/<run_id>.tar.gz`; the activations go in `runs/<run_id>_activations.tar` |

Everything a run writes is under `runs/<run_id>/`. A failed stage is recorded, and
later stages are skipped (`--continue-on-error` overrides this). `fits`, `analyze`,
`report` and `package` always run. `bash run_experiment.sh --help` lists every option.

## Step by step

```bash
python -m leakage.run_generation --model qwen3_8b     # both datasets, then the bespoke follow-ups
python -m leakage.phase3 --model qwen3_8b             # parse, latent fits, beliefs, retention
python -m leakage.curse                               # outputs/curse/*.csv and RESULTS.md
python -m circuit.cli --model qwen3_32b --stages all  # zero-prior discovery, proofs & prefix-swaps
```

`SO_CONFIG`, `SO_DATA_DIR`, `SO_RESULTS_DIR` and `SO_DATASETS_DIR`
redirect a run (`leakage/config.py`). `--cases N` runs a seeded sample of N CKD patients.

## Calls per model

| Part | Calls |
|---|---|
| CKD main battery: 150 patients × 531 prompts | 79,650 |
| CKD high-threshold supplement | 45,900 |
| CKD role swaps | 1,500 |
| Bespoke: 248 runs of the 190 prompts × 20 samples | 4,960 |
| Bespoke: comprehension follow-ups | 1,120 |

Probability answers, in both datasets, reason first and then give JSON (at most 4,096
output tokens); the CKD multiple-choice answers reason first and end with a `Choice:` line
(also at most 4,096). Sampling
is at temperature 1, with thinking off and no system prompt.

## The generation cache

Responses are cached in `data/generation_cache/<model>.jsonl`. Each item is keyed by
`sha256([model, dataset, case, condition, output, replicate(, sample)])`. Reruns reuse successful calls and retry failed calls. A cached record is refused if its prompt, or its generation settings
(base seed, sampling, dtype, chat template or weight revision), differ from the current run. Local backends save prompt and emitted token IDs. The optional vLLM choice diagnostic keeps first-token log probabilities when enabled.

| Backend | Use |
|---|---|
| `vllm` | Qwen3 8B and 14B on CUDA; one seed per item |
| `hf` | transformers fallback (`qwen3_8b_hf`), and `qwen3_0_6b_hf` for a CPU check of the chat template and parsing |
| `synthetic` | text written from known λ, φ and noise; `tests.test_pipeline` runs it |

## Tests

```bash
python -m unittest tests.test_circuit tests.test_datasets tests.test_leakage tests.test_generation tests.test_runner
python -m unittest tests.test_pipeline                  # end to end on the synthetic backend (minutes)
```
