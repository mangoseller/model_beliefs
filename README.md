# Second-order beliefs and lookup circuits in language models

When a model reports what someone else believes, how much of its own private evidence leaks in,
and what internal circuit causes that leakage? This repository measures the *curse of knowledge*
and mechanistically localizes, transcribes, and verifies the underlying 4-stage record-lookup and
lookback circuit across **Qwen3 8B, 14B, and 32B**, building on Smolin and Wilder,
*Beliefs and Behavior in Language Models* ([arXiv:2609.07943](https://arxiv.org/abs/2609.07943)).

## The behavioral experiment

The model reads a patient's record. PERSON has a record of the same patient that is missing some
fields (partial) or has altered fields (false).

| We ask the model | Condition | Example |
| --- | --- | --- |
| Its own view, from the full record | A | 30% |
| Its own view, from PERSON's record | B | 12% |
| What PERSON thinks; it sees only PERSON's record | M | 13% |
| What PERSON thinks; it has the full record, PERSON the partial one | C | 25% |
| What PERSON thinks, if PERSON had the full record | D | 28% |

**Leakage** $\lambda$ is where C falls between M and D in log-odds $\ell$: $0$ means the model
kept its private evidence out of PERSON's belief, $1$ means it all leaked in. Across cases, with
$x = \ell_A - \ell_B$ and $x'$ from a second independent run:

$$
\lambda = \frac{\beta_C}{\beta_D}, \qquad
\rho = \frac{\mathrm{Cov}(x, x')}{\mathrm{Var}(x)}, \qquad
\varphi = \frac{\beta_D}{\rho}, \qquad
\tau = \frac{\beta_D - \beta_C}{\rho},
$$

where $\beta_C$ and $\beta_D$ are the slopes of $\ell_C - \ell_M$ and $\ell_D - \ell_M$ on $x$.

## Running it

On a Linux machine with an NVIDIA GPU:

```bash
git clone https://github.com/mangoseller/model_beliefs && cd model_beliefs
bash run_experiment.sh --smoke                                       # quick behavioral check
nohup bash run_experiment.sh > run.out 2>&1 &                        # behavioral leakage run
bash run_experiment.sh --circuit --models qwen3_8b qwen3_14b         # behavioral + circuit suite
bash run_experiment.sh --circuit-only --model qwen3_32b --stages all # circuit suite only (8B/14B/32B)
```

This installs dependencies, runs the selected stages, and packages results into
`runs/<run_id>.tar.gz`. Run `bash run_experiment.sh --help` for all options.

## Layout

```text
leakage/           behavioral second-order CKD experiment, latent belief model, estimators & runner
circuit/           4-stage lookup, leakage & lookback circuit for Qwen3 8B / 14B / 32B (circuit/README.md)
datasets/          unified dataset loader & prompt builders (datasets/datasets.py) + bundled inputs
tests/             unit and end-to-end tests
requirements/      pinned dependencies for run_experiment.sh
```
