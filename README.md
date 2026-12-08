# Second-order beliefs in language models

When a model reports what someone else believes, how much of its own private evidence leaks in?
This repository measures that *curse of knowledge* in Qwen3 8B and 14B, building on Smolin and
Wilder, *Beliefs and Behavior in Language Models*
([arXiv:2609.07943](https://arxiv.org/abs/2609.07943)).

## The experiment

The model reads a patient's record. PERSON has a record of the same patient that is missing some
fields.

| We ask the model | Condition | Example |
| --- | --- | --- |
| Its own view, from the full record | A | 30% |
| Its own view, from PERSON's record | B | 12% |
| What PERSON thinks; it sees only PERSON's record | M | 13% |
| What PERSON thinks; it has the full record, PERSON the partial one | C | 25% |
| What PERSON thinks, if PERSON had the full record | D | 28% |

**Leakage** $\lambda$ is where C falls between M and D in log-odds $\ell$: $0$ means the model
kept its private evidence out of PERSON's belief, $1$ means it all leaked in. Here
$\lambda = (\ell_C - \ell_M)/(\ell_D - \ell_M) \approx 0.84$; people score about $0.51$
(Camerer, Loewenstein and Weber, 1989).

![What λ, φ and τ measure](docs/curse_schematic.png)

Across cases, with $x = \ell_A - \ell_B$ and $x'$ the same gap from a second, independent run:

$$
\lambda = \frac{\beta_C}{\beta_D}, \qquad
\rho = \frac{\mathrm{Cov}(x, x')}{\mathrm{Var}(x)}, \qquad
\varphi = \frac{\beta_D}{\rho}, \qquad
\tau = \frac{\beta_D - \beta_C}{\rho},
$$

where $\beta_C$ and $\beta_D$ are the slopes of $\ell_C - \ell_M$ and $\ell_D - \ell_M$ on $x$. $\rho$
corrects for noise in $x$, $\varphi$ is how strongly PERSON's belief follows the evidence, and $\tau$
is a theory-of-mind score.

The study runs two settings, PERSON missing evidence and PERSON given altered evidence. The full
design is in [`docs/design.md`](docs/design.md).

## Running it

On a Linux machine with an NVIDIA GPU:

```bash
git clone https://github.com/mangoseller/model_beliefs && cd model_beliefs
bash run_experiment.sh --smoke                                    # quick behavioral check
nohup bash run_experiment.sh > run.out 2>&1 &                     # behavioral second-order run
bash run_experiment.sh --circuit --models qwen3_8b qwen3_14b      # behavioral + circuit suite
bash run_experiment.sh --circuit-only --model qwen3_32b --stages all  # circuit suite only (8B/14B/32B)
```

This installs everything, runs the experiment on both models, and packages the results as
`runs/<run_id>.tar.gz`. Start with `RUN_REPORT.md` inside it. Details are in
[`docs/running.md`](docs/running.md).

## Layout

```
leakage/           behavioral second-order CKD experiment, latent belief model, and runner
circuit/           unified 4-stage lookup, leakage & lookback circuit for Qwen3 8B / 14B / 32B (circuit/README.md)
datasets/          experiment input datasets (CKD v3, NHANES 500-patient pool, simple prompts)
docs/              design, running, data formats
tests/             unit and end-to-end tests
requirements/      pinned dependencies for run_experiment.sh
```
