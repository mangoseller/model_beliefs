"""One-dimensional probabilistic latent-belief model (Methods, "Latent variable model"; all figures).

Each case has a scalar latent belief ``z`` in (0, 1) with a fitted prior; every
visible output is conditionally independent given ``z``::

    z_i ~ p(z)
    y_ij | z_i ~ p_j(y_ij | z_i, theta_j)

* Prior: Gauss-Legendre quadrature weights on (0, 1) times a free log-density
  that is piecewise linear in ``logit(z)`` between seven evenly spaced knots
  (renormalised over the quadrature grid).
* Stated probability: Beta likelihood with mean ``z`` (this anchors the scale)
  and a fitted precision.
* Binary decisions: ``logit P(y=1|z) = a_j + b_j logit(z)`` with ``b_j > 0``.
  Stated thresholds are metadata only; they do not enter the likelihood.
* Ordinal reports: ordered logit with score ``b_j logit(z)``.
* ``response_curve="monotone_spline"`` (Appendix sensitivity analysis) replaces
  each linear score in ``logit(z)`` by a monotone piecewise-linear curve with
  knots at fixed latent probabilities.

``z`` is integrated out on the quadrature grid; missing outputs are handled by
masking their likelihood. Parameters are fitted by maximum marginal likelihood
(full-batch Adam, early stopping on validation NLL).

Public API: :class:`OutputSpec`, :class:`ProbabilisticLatentModel`,
:class:`FitConfig`, :func:`fit_model`, :func:`restore_model`, :func:`likelihood_values`.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd

os.environ.setdefault("TORCH_DISABLE_DYNAMO", "1")
import torch  # noqa: E402
import torch.nn as nn  # noqa: E402
import torch.nn.functional as F  # noqa: E402

PRIOR_KNOTS = 7
LATENT_PRIOR_ROW_NAME = "__latent_prior__"


@dataclass(frozen=True)
class OutputSpec:
    """Observation family of one visible output.

    ``kind`` is ``probability``, ``binary`` or ``ordinal``.  ``observation_column``
    names the dataset column holding the likelihood-scale value when it differs
    from ``name``.
    """

    name: str
    kind: str
    nominal_threshold: float | None = None
    n_categories: int | None = None
    observation_column: str | None = None


def gauss_legendre_grid(
    n_points: int, *, dtype: torch.dtype = torch.float64
) -> tuple[torch.Tensor, torch.Tensor]:
    """Return nodes on [0, 1] and weights normalized for a Uniform(0, 1) prior."""

    if int(n_points) < 2:
        raise ValueError("quadrature requires at least two points")
    nodes, weights = np.polynomial.legendre.leggauss(int(n_points))
    nodes = (nodes + 1.0) / 2.0
    weights = weights / 2.0
    return torch.as_tensor(nodes, dtype=dtype), torch.as_tensor(weights, dtype=dtype)


def logit(value: float | torch.Tensor, eps: float = 1e-9) -> float | torch.Tensor:
    if isinstance(value, torch.Tensor):
        bounded = value.clamp(eps, 1.0 - eps)
        return torch.log(bounded) - torch.log1p(-bounded)
    bounded_float = min(1.0 - eps, max(eps, float(value)))
    return math.log(bounded_float) - math.log1p(-bounded_float)


def inverse_softplus(value: float) -> float:
    if value <= 0.0:
        raise ValueError(f"inverse softplus needs a positive value, got {value}")
    if value > 20.0:
        return value + math.log1p(-math.exp(-value))
    return math.log(math.expm1(value))


class OutputParameters(nn.ParameterDict):
    def _key_to_attr(self, key: str) -> str:
        return super()._key_to_attr(key).replace("%", "%25").replace(".", "%2E")


class ProbabilisticLatentModel(nn.Module):
    """Mixed-output latent-trait model with a fitted latent prior."""

    min_slope = 1e-3
    min_gap = 1e-3

    def __init__(
        self,
        specs: Sequence[OutputSpec],
        *,
        quadrature_points: int = 128,
        probability_epsilon: float = 1e-4,
        prior_knots: int = PRIOR_KNOTS,
        dtype: torch.dtype = torch.float64,
    ) -> None:
        super().__init__()
        self.specs = tuple(specs)
        if not self.specs:
            raise ValueError("at least one output specification is required")
        if not 0.0 < float(probability_epsilon) < 0.5:
            raise ValueError("probability_epsilon must lie in (0, 0.5)")
        self.probability_epsilon = float(probability_epsilon)
        if int(prior_knots) < 3:
            raise ValueError("a fitted latent prior needs at least three knots")
        self.prior_knots = int(prior_knots)
        self.dtype = dtype

        nodes, weights = gauss_legendre_grid(quadrature_points, dtype=dtype)
        self.register_buffer("z_grid", nodes)
        self.register_buffer("log_prior_weights", torch.log(weights))
        self.register_buffer("logit_z_grid", logit(nodes))

        self.register_buffer(
            "prior_knot_logits",
            torch.linspace(float(self.logit_z_grid[0]), float(self.logit_z_grid[-1]), self.prior_knots, dtype=dtype),
        )
        self.prior_knot_values = nn.Parameter(torch.zeros(self.prior_knots, dtype=dtype))
        self.raw_probability_precision = nn.Parameter(torch.tensor(inverse_softplus(18.0), dtype=dtype))

        self.binary_intercepts = OutputParameters()
        self.binary_raw_slopes = OutputParameters()
        self.ordinal_raw_slopes = OutputParameters()
        self.ordinal_first_cutpoints = OutputParameters()
        self.ordinal_raw_gaps = OutputParameters()

        slope_start = inverse_softplus(1.0 - self.min_slope)
        gap_start = inverse_softplus(1.0 - self.min_gap)
        for spec in self.specs:
            if spec.kind == "probability":
                continue
            if spec.kind == "binary":
                self.binary_raw_slopes[spec.name] = nn.Parameter(torch.tensor(slope_start, dtype=dtype))
                self.binary_intercepts[spec.name] = nn.Parameter(torch.tensor(0.0, dtype=dtype))
                continue
            if spec.kind == "ordinal":
                n_categories = int(spec.n_categories or 0)
                if n_categories < 2:
                    raise ValueError(f"ordinal output {spec.name!r} needs at least two categories")
                self.ordinal_raw_slopes[spec.name] = nn.Parameter(torch.tensor(slope_start, dtype=dtype))
                self.ordinal_first_cutpoints[spec.name] = nn.Parameter(torch.tensor(-1.5, dtype=dtype))
                self.ordinal_raw_gaps[spec.name] = nn.Parameter(torch.full((n_categories - 2,), gap_start, dtype=dtype))
                continue
            raise ValueError(f"unknown output kind {spec.kind!r} for {spec.name!r}")

    def prior_log_weights(self) -> torch.Tensor:
        """Normalized log quadrature weights under the fitted latent prior."""

        x = self.prior_knot_logits
        y = self.prior_knot_values
        interval = torch.bucketize(self.logit_z_grid, x[1:-1])
        x0 = x[interval]
        x1 = x[interval + 1]
        weight = ((self.logit_z_grid - x0) / (x1 - x0)).clamp(0.0, 1.0)
        log_density = y[interval] + weight * (y[interval + 1] - y[interval])
        unnormalized = self.log_prior_weights + log_density
        return unnormalized - torch.logsumexp(unnormalized, dim=0)

    @property
    def probability_precision(self) -> torch.Tensor:
        return 2.0 + F.softplus(self.raw_probability_precision)

    def binary_slope(self, name: str) -> torch.Tensor:
        return self.min_slope + F.softplus(self.binary_raw_slopes[name])

    def binary_intercept(self, spec: OutputSpec) -> torch.Tensor:
        return self.binary_intercepts[spec.name]

    def binary_logits(self, spec: OutputSpec) -> torch.Tensor:
        """logit P(y=1 | z_q) on the quadrature grid."""
        return self.binary_intercept(spec) + self.binary_slope(spec.name) * self.logit_z_grid

    def binary_implied_threshold(self, spec: OutputSpec) -> torch.Tensor:
        """Return z where the fitted Bernoulli probability equals one half."""
        return torch.sigmoid(-self.binary_intercept(spec) / self.binary_slope(spec.name))

    def ordinal_slope(self, name: str) -> torch.Tensor:
        return self.min_slope + F.softplus(self.ordinal_raw_slopes[name])

    def ordinal_cutpoints(self, spec: OutputSpec) -> torch.Tensor:
        first = self.ordinal_first_cutpoints[spec.name].reshape(1)
        raw_gaps = self.ordinal_raw_gaps[spec.name]
        if raw_gaps.numel() == 0:
            return first
        gaps = self.min_gap + F.softplus(raw_gaps)
        return torch.cat((first, first + torch.cumsum(gaps, dim=0)))

    def ordinal_probabilities(self, spec: OutputSpec) -> torch.Tensor:
        """Return P(y=c | z_q) with shape [quadrature_point, category]."""
        score = self.ordinal_slope(spec.name) * self.logit_z_grid
        cutpoints = self.ordinal_cutpoints(spec)
        cumulative = torch.sigmoid(cutpoints[None, :] - score[:, None])
        pieces = [cumulative[:, :1]]
        if cumulative.shape[1] > 1:
            pieces.append(cumulative[:, 1:] - cumulative[:, :-1])
        pieces.append(1.0 - cumulative[:, -1:])
        probabilities = torch.cat(pieces, dim=1)
        return probabilities.clamp_min(torch.finfo(self.dtype).tiny)

    def probability_mean(self) -> torch.Tensor:
        """The direct-probability likelihood anchors E[y | z] to z."""

        return self.z_grid

    def conditional_mean(self, spec: OutputSpec) -> torch.Tensor:
        """E[y | z_q] on the likelihood scale (ordinal categories are 1..K)."""

        if spec.kind == "probability":
            return self.probability_mean()
        if spec.kind == "binary":
            return torch.sigmoid(self.binary_logits(spec))
        if spec.kind == "ordinal":
            probabilities = self.ordinal_probabilities(spec)
            categories = torch.arange(
                1,
                probabilities.shape[1] + 1,
                dtype=self.dtype,
                device=self.z_grid.device,
            )
            return probabilities @ categories
        raise ValueError(spec.kind)

    # Likelihood
    def output_log_prob(self, output_index: int, observations: torch.Tensor) -> torch.Tensor:
        """Return log p(y_i | z_q) with shape [case, quadrature_point]."""

        spec = self.specs[int(output_index)]
        values = observations.to(dtype=self.dtype, device=self.z_grid.device).reshape(-1)
        finite = torch.isfinite(values)
        safe_values = torch.where(finite, values, torch.zeros_like(values))

        if spec.kind == "probability":
            y = safe_values.clamp(self.probability_epsilon, 1.0 - self.probability_epsilon)
            mean = self.probability_mean()
            precision = self.probability_precision
            alpha = mean * precision
            beta = (1.0 - mean) * precision
            log_normalizer = torch.lgamma(alpha + beta) - torch.lgamma(alpha) - torch.lgamma(beta)
            result = (
                log_normalizer[None, :]
                + (alpha[None, :] - 1.0) * torch.log(y[:, None])
                + (beta[None, :] - 1.0) * torch.log1p(-y[:, None])
            )
        elif spec.kind == "binary":
            logits = self.binary_logits(spec)
            result = (
                safe_values[:, None] * F.logsigmoid(logits)[None, :]
                + (1.0 - safe_values[:, None]) * F.logsigmoid(-logits)[None, :]
            )
        elif spec.kind == "ordinal":
            probabilities = self.ordinal_probabilities(spec)
            categories = safe_values.to(torch.long) - 1
            categories = categories.clamp(0, probabilities.shape[1] - 1)
            result = torch.log(probabilities[:, categories].T)
        else:  # pragma: no cover - constructor rejects unknown kinds
            raise ValueError(spec.kind)

        return torch.where(finite[:, None], result, torch.zeros_like(result))

    def validate_observations(self, observations: np.ndarray | torch.Tensor) -> None:
        values = torch.as_tensor(observations, dtype=self.dtype)
        if values.ndim != 2 or values.shape[1] != len(self.specs):
            raise ValueError(
                f"expected observations with shape [n, {len(self.specs)}], got {tuple(values.shape)}"
            )
        for output_index, spec in enumerate(self.specs):
            column = values[:, output_index]
            column = column[torch.isfinite(column)]
            if column.numel() == 0:
                continue
            if spec.kind in {"probability", "binary"} and (
                torch.any(column < 0.0) or torch.any(column > 1.0)
            ):
                raise ValueError(f"{spec.name} contains values outside [0, 1]")
            if spec.kind == "binary" and torch.any((column != 0.0) & (column != 1.0)):
                raise ValueError(f"{spec.name} contains non-binary values")
            if spec.kind == "ordinal":
                n_categories = int(spec.n_categories or 0)
                if torch.any(column != torch.round(column)) or torch.any(column < 1) or torch.any(
                    column > n_categories
                ):
                    raise ValueError(
                        f"{spec.name} must contain integer categories 1..{n_categories}"
                    )

    def log_likelihood_by_output(self, observations: torch.Tensor) -> torch.Tensor:
        """Return shape [case, output, quadrature_point]."""

        return torch.stack(
            [self.output_log_prob(j, observations[:, j]) for j in range(len(self.specs))],
            dim=1,
        )

    def marginal_log_prob(
        self,
        observations: torch.Tensor,
        include_outputs: Sequence[int] | None = None,
    ) -> torch.Tensor:
        """Evaluate log integral p(z) product_j p(y_j | z) dz per case."""

        log_by_output = self.log_likelihood_by_output(observations)
        if include_outputs is not None:
            indices = torch.as_tensor(include_outputs, dtype=torch.long, device=observations.device)
            log_by_output = log_by_output.index_select(1, indices)
        joint = log_by_output.sum(dim=1) + self.prior_log_weights()[None, :]
        return torch.logsumexp(joint, dim=1)

    def posterior_log_weights(
        self,
        observations: torch.Tensor,
        include_outputs: Sequence[int] | None = None,
    ) -> torch.Tensor:
        """Return normalized log p(z_q | selected observations) for every case."""

        log_by_output = self.log_likelihood_by_output(observations)
        if include_outputs is not None:
            indices = torch.as_tensor(include_outputs, dtype=torch.long, device=observations.device)
            log_by_output = log_by_output.index_select(1, indices)
        log_joint = log_by_output.sum(dim=1) + self.prior_log_weights()[None, :]
        return log_joint - torch.logsumexp(log_joint, dim=1, keepdim=True)

    def regularization(self) -> torch.Tensor:
        terms = [parameter.square().mean() for parameter in self.parameters()]
        return torch.stack(terms).mean() if terms else torch.zeros((), dtype=self.dtype)

    # Export
    def parameter_rows(self) -> list[dict[str, Any]]:
        """Derived parameters, in the layout of parameters.csv."""
        rows: list[dict[str, Any]] = []
        with torch.no_grad():
            for spec in self.specs:
                base = {"output_name": spec.name, "output_kind": spec.kind}
                if spec.kind == "probability":
                    rows.append({**base, "parameter": "precision", "value": float(self.probability_precision)})
                elif spec.kind == "binary":
                    rows.append({**base, "parameter": "nominal_threshold", "value": spec.nominal_threshold})
                    rows.append({**base, "parameter": "implied_threshold", "value": float(self.binary_implied_threshold(spec))})
                    rows.append({**base, "parameter": "slope", "value": float(self.binary_slope(spec.name))})
                    rows.append({**base, "parameter": "intercept", "value": float(self.binary_intercept(spec))})
                elif spec.kind == "ordinal":
                    rows.append({**base, "parameter": "slope", "value": float(self.ordinal_slope(spec.name))})
                    for idx, val in enumerate(self.ordinal_cutpoints(spec), start=1):
                        rows.append({**base, "parameter": f"cutpoint_{idx}", "value": float(val)})
            base = {"output_name": LATENT_PRIOR_ROW_NAME, "output_kind": "latent_prior"}
            rows.extend({**base, "parameter": f"prior_knot_value_{i}", "value": float(v)}
                        for i, v in enumerate(self.prior_knot_values, start=1))
        return rows


# Fitting
@dataclass(frozen=True)
class FitConfig:
    epochs: int = 30000
    patience: int = 500
    min_delta: float = 1e-5
    learning_rate: float = 2e-2
    # The paper's fits are unpenalized.  The zero-weighted penalty term stays in
    # the objective because removing it changes floating-point rounding.
    l2: float = 0.0
    progress_every: int = 2000


def fit_model(
    model: nn.Module,
    train_values: np.ndarray,
    validation_values: np.ndarray,
    config: FitConfig,
    *,
    progress_label: str = "model",
) -> dict[str, Any]:
    """Maximum marginal likelihood with early stopping on validation NLL.

    Works for any model exposing ``validate_observations``,
    ``marginal_log_prob``, ``regularization`` and ``dtype`` (also the 2-D model).
    The best-validation state is restored before returning.
    """

    model.validate_observations(train_values)
    model.validate_observations(validation_values)
    train = torch.as_tensor(train_values, dtype=model.dtype, device=model.z_grid.device)
    validation = torch.as_tensor(validation_values, dtype=model.dtype, device=model.z_grid.device)
    optimizer = torch.optim.Adam(model.parameters(), lr=float(config.learning_rate))

    best_state: dict[str, torch.Tensor] | None = None
    best_validation_nll = math.inf
    best_epoch = -1
    stale = 0
    epochs_ran = 0

    for epoch in range(int(config.epochs)):
        model.train()
        optimizer.zero_grad()
        train_nll_tensor = -model.marginal_log_prob(train).mean()
        objective = train_nll_tensor + float(config.l2) * model.regularization()
        if not torch.isfinite(objective):
            raise RuntimeError(f"non-finite training objective at epoch {epoch}")
        objective.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=10.0)
        optimizer.step()
        epochs_ran = epoch + 1

        model.eval()
        with torch.no_grad():
            validation_nll = float(-model.marginal_log_prob(validation).mean())
            train_nll = float(train_nll_tensor)
        if validation_nll < best_validation_nll - float(config.min_delta):
            best_state = {
                name: value.detach().cpu().clone() for name, value in model.state_dict().items()
            }
            best_validation_nll = validation_nll
            best_epoch = epoch
            stale = 0
        else:
            stale += 1

        if int(config.progress_every) > 0 and (
            epoch == 0 or (epoch + 1) % int(config.progress_every) == 0
        ):
            print(
                f"[{progress_label}] epoch={epoch + 1} train_nll={train_nll:.6f} "
                f"validation_nll={validation_nll:.6f}",
                flush=True,
            )
        if stale >= int(config.patience):
            break

    if best_state is None:
        raise RuntimeError("fit never produced a finite validation objective")
    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        best_train_nll = float(-model.marginal_log_prob(train).mean())
    return {
        "fit_success": 1,
        "best_epoch": int(best_epoch),
        "epochs_ran": int(epochs_ran),
        "best_train_mean_nll": float(best_train_nll),
        "best_validation_mean_nll": float(best_validation_nll),
    }


# Restoring fitted models
def _parameter_lookup(rows: pd.DataFrame, output_name: str, parameter: str) -> float:
    selected = rows[(rows["output_name"] == output_name) & (rows["parameter"] == parameter)]
    if len(selected) != 1:
        raise ValueError(f"expected one parameter row for {output_name}/{parameter}, found {len(selected)}")
    return float(selected["value"].iloc[0])


def restore_model(
    specs: Sequence[OutputSpec],
    parameter_rows: pd.DataFrame,
    *,
    quadrature_points: int,
    probability_epsilon: float,
) -> ProbabilisticLatentModel:
    """Rebuild a fitted model (on CPU, in eval mode) from its parameters.csv rows."""
    model = ProbabilisticLatentModel(specs, quadrature_points=int(quadrature_points), probability_epsilon=float(probability_epsilon))
    with torch.no_grad():
        knots = [_parameter_lookup(parameter_rows, LATENT_PRIOR_ROW_NAME, f"prior_knot_value_{i}")
                 for i in range(1, model.prior_knot_values.numel() + 1)]
        model.prior_knot_values.copy_(torch.tensor(knots, dtype=model.dtype))
        for spec in specs:
            name = spec.name
            if spec.kind == "probability":
                prec = _parameter_lookup(parameter_rows, name, "precision")
                model.raw_probability_precision.copy_(torch.tensor(inverse_softplus(prec - 2.0), dtype=model.dtype))
            elif spec.kind == "binary":
                slope = _parameter_lookup(parameter_rows, name, "slope")
                model.binary_raw_slopes[name].copy_(torch.tensor(inverse_softplus(slope - model.min_slope), dtype=model.dtype))
                model.binary_intercepts[name].copy_(torch.tensor(_parameter_lookup(parameter_rows, name, "intercept"), dtype=model.dtype))
            elif spec.kind == "ordinal":
                slope = _parameter_lookup(parameter_rows, name, "slope")
                model.ordinal_raw_slopes[name].copy_(torch.tensor(inverse_softplus(slope - model.min_slope), dtype=model.dtype))
                cuts = np.array([_parameter_lookup(parameter_rows, name, f"cutpoint_{i}") for i in range(1, int(spec.n_categories or 0))], dtype=float)
                model.ordinal_first_cutpoints[name].copy_(torch.tensor(cuts[0], dtype=model.dtype))
                if len(cuts) > 1:
                    model.ordinal_raw_gaps[name].copy_(torch.tensor([inverse_softplus(g - model.min_gap) for g in np.diff(cuts)], dtype=model.dtype))
            else:
                raise ValueError(spec.kind)
    model.eval()
    return model


def likelihood_values(frame: pd.DataFrame, specs: Sequence[OutputSpec]) -> np.ndarray:
    """[case, output] matrix of likelihood-scale values (NaN = missing)."""
    columns = [spec.observation_column or spec.name for spec in specs]
    missing = [column for column in columns if column not in frame]
    if missing:
        raise ValueError(f"dataset is missing likelihood columns: {', '.join(missing)}")
    return frame[columns].to_numpy(dtype=float)
