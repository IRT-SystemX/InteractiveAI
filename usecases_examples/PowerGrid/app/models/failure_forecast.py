"""Runtime failure forecasting for PowerGrid overload events.

This is the inference-only subset of the failure forecast implemented in the
RL_agent_failure_forecast project.  It deliberately owns its history and model
loading inside the simulator so InteractiveAI does not need a forecasting API.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from app.models.explainability import RuleExplainer


HORIZON_STEPS = 12
STEP_MINUTES = 5
HISTORY_STEPS = 2016

LOGGER = logging.getLogger(__name__)

CLASSIFIER_FEATURES = [
    "line_id_encoded",
    "sum_load_p",
    "sum_load_q",
    "sum_gen_p",
    "var_line_rho",
    "avg_line_rho",
    "max_line_rho",
    "nb_rho_ge_0.95",
    "load_gen_ratio",
    "fcast_sum_load_p",
    "fcast_sum_load_q",
    "fcast_sum_gen_p",
    "fcast_var_line_rho",
    "fcast_avg_line_rho",
    "fcast_max_line_rho",
    "fcast_nb_rho_ge_0.95",
    "aleatoric_load_p_mean",
    "aleatoric_load_q_mean",
    "aleatoric_gen_p_mean",
    "epistemic_before",
    "epistemic_after",
]


@dataclass(frozen=True)
class ObservationHistoryEntry:
    """Small immutable subset of an observation needed by the forecasters."""

    load_p: np.ndarray
    load_q: np.ndarray
    gen_p: np.ndarray

    @classmethod
    def from_observation(cls, obs: Any) -> "ObservationHistoryEntry":
        return cls(
            load_p=np.asarray(obs.load_p, dtype=float).copy(),
            load_q=np.asarray(obs.load_q, dtype=float).copy(),
            gen_p=np.asarray(obs.gen_p, dtype=float).copy(),
        )


def _cyclic(value: float, period: float) -> Tuple[float, float]:
    return (
        float(np.cos(2 * np.pi * value / period)),
        float(np.sin(2 * np.pi * value / period)),
    )


def get_features_with_history(
    history: Sequence[ObservationHistoryEntry], obs: Any
) -> np.ndarray:
    """Build current, 1-hour, 1-day and 1-week injection features."""
    sizes = (len(obs.load_p), len(obs.load_q), len(obs.gen_p))

    def values(lag_steps: int, attr: str, size: int) -> np.ndarray:
        if len(history) <= lag_steps:
            return np.full(size, np.nan, dtype=float)
        return np.asarray(getattr(history[-1 - lag_steps], attr), dtype=float)

    injection_features = np.concatenate([
        np.asarray(obs.load_p, dtype=float),
        np.asarray(obs.load_q, dtype=float),
        np.asarray(obs.gen_p, dtype=float),
        values(12, "load_p", sizes[0]),
        values(12, "load_q", sizes[1]),
        values(12, "gen_p", sizes[2]),
        values(288, "load_p", sizes[0]),
        values(288, "load_q", sizes[1]),
        values(288, "gen_p", sizes[2]),
        values(2016, "load_p", sizes[0]),
        values(2016, "load_q", sizes[1]),
        values(2016, "gen_p", sizes[2]),
    ])
    hour_cos, hour_sin = _cyclic(getattr(obs, "hour_of_day", 0), 24)
    minute_cos, minute_sin = _cyclic(getattr(obs, "minute_of_hour", 0), 60)
    dow_cos, dow_sin = _cyclic(getattr(obs, "day_of_week", 0), 7)
    temporal = np.asarray([
        getattr(obs, "day", 1),
        hour_cos,
        hour_sin,
        minute_cos,
        minute_sin,
        dow_cos,
        dow_sin,
    ])
    return np.concatenate([injection_features, temporal]).astype(float)


def _grid_stats(obs: Any) -> Dict[str, float]:
    rho = np.asarray(obs.rho, dtype=float)
    return {
        "sum_load_p": float(np.sum(obs.load_p)),
        "sum_load_q": float(np.sum(obs.load_q)),
        "sum_gen_p": float(np.sum(obs.gen_p)),
        "var_line_rho": float(np.var(rho)),
        "avg_line_rho": float(np.mean(rho)),
        "max_line_rho": float(np.max(rho)),
        "nb_rho_ge_0.95": int(np.sum(rho >= 0.95)),
    }


def _no_op(env: Any, obs: Any) -> Any:
    try:
        return env.action_space({})
    except Exception:
        return obs._obs_env._helper_action_env({})


def _simulate_forecast(
    obs: Any,
    injection: Dict[str, np.ndarray],
    line_id: Optional[int] = None,
) -> Tuple[Any, bool]:
    """Simulate the forecast injections on the current grid, optionally without one line.

    The injections are set in the action and simulated at the current step
    (time_step=0), from the real observation, so the current topology is kept.
    Returns the simulated observation and whether the grid failed (game over,
    e.g. a diverging power flow). obs.get_simulator() is not used: in this
    environment it never converges once a substation has been split to bus 2,
    which the scenarios do from their first steps.
    """
    action_dict: Dict[str, Any] = {"injection": injection}
    if line_id is not None:
        action_dict["set_line_status"] = [(line_id, -1)]
    action = obs._obs_env._helper_action_env(action_dict)
    simulated_obs, _, done, _ = obs.simulate(action, time_step=0)
    return simulated_obs, bool(done)


def _line_id(env: Any, line_name: str) -> int:
    normalized = str(line_name).replace("line_", "")
    for index, name in enumerate(getattr(env, "name_line", ())):
        if str(name).replace("line_", "") == normalized:
            return int(index)
    try:
        return int(line_name)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unknown Grid2Op line: {line_name!r}") from exc


@dataclass(frozen=True)
class FailureForecastArtifacts:
    """Trained models and metadata of one artifact directory, shared read-only."""

    artifact_dir: Path
    mean_model: Any
    aleatoric_model: Any
    classifier: Any
    metadata: Dict[str, Any]
    rule_explainer: RuleExplainer


REQUIRED_FILES = (
    "mean_forecaster.pkl",
    "aleatoric_forecaster.pkl",
    "failure_classifier.pkl",
    "failure_classifier_metadata.json",
)

_ARTIFACTS_CACHE: Dict[Path, FailureForecastArtifacts] = {}
_ARTIFACTS_LOCK = threading.Lock()


def load_artifacts(artifact_dir: str | Path) -> FailureForecastArtifacts:
    """Load the artifacts of a directory once per process and reuse them.

    The two forecasters are several hundred MB and take about 20 s to unpickle,
    so loading them on every simulation (re)load would block the dashboard.
    """
    key = Path(artifact_dir).resolve()
    with _ARTIFACTS_LOCK:
        cached = _ARTIFACTS_CACHE.get(key)
        if cached is not None:
            return cached

        import joblib

        missing = [
            name for name in REQUIRED_FILES
            if not (key / name).is_file()
        ]
        if missing:
            raise FileNotFoundError(
                "Missing failure forecast artifacts in "
                f"{artifact_dir}: {', '.join(missing)}"
            )
        artifacts = FailureForecastArtifacts(
            artifact_dir=key,
            mean_model=joblib.load(key / "mean_forecaster.pkl"),
            aleatoric_model=joblib.load(key / "aleatoric_forecaster.pkl"),
            classifier=joblib.load(key / "failure_classifier.pkl"),
            metadata=json.loads(
                (key / "failure_classifier_metadata.json").read_text(
                    encoding="utf-8"
                )
            ),
            rule_explainer=RuleExplainer(key / "explainability" / "rules"),
        )
        _ARTIFACTS_CACHE[key] = artifacts
        return artifacts


class FailureForecastService:
    """Score overloads with shared trained artifacts and this run's history."""

    REQUIRED_FILES = REQUIRED_FILES

    def __init__(self, artifact_dir: str | Path):
        artifacts = load_artifacts(artifact_dir)
        self.artifact_dir = Path(artifact_dir)
        self.mean_model = artifacts.mean_model
        self.aleatoric_model = artifacts.aleatoric_model
        self.classifier = artifacts.classifier
        self.metadata = artifacts.metadata
        self.features = list(self.metadata.get("features", CLASSIFIER_FEATURES))
        self.line_map = {
            str(name).replace("line_", ""): int(encoded)
            for name, encoded in self.metadata.get("line_map", {}).items()
        }
        self.threshold = float(self.metadata.get("decision_threshold", 0.5))
        self._validate_bundle()
        self.rule_explainer = artifacts.rule_explainer
        self.history: Deque[ObservationHistoryEntry] = deque(
            maxlen=HISTORY_STEPS + 1
        )
        self.last_recorded_step: Optional[int] = None

    def _validate_bundle(self) -> None:
        """Reject incomplete or mixed-generation deployment artifacts."""
        if self.features != CLASSIFIER_FEATURES:
            raise ValueError(
                "Failure forecast classifier features do not match this "
                "PowerGrid runtime. Deploy a compatible metadata/model bundle."
            )
        if not self.line_map:
            raise ValueError("Failure forecast metadata has an empty line mapping")
        horizon_steps = self.metadata.get("forecast_horizon_steps")
        if horizon_steps != HORIZON_STEPS:
            raise ValueError(
                "Failure forecast metadata has an incompatible horizon: "
                f"expected {HORIZON_STEPS} steps, got {horizon_steps!r}"
            )
        classifier_width = getattr(self.classifier, "n_features_in_", None)
        if classifier_width is not None and int(classifier_width) != len(self.features):
            raise ValueError(
                "Failure classifier input width does not match its metadata: "
                f"model expects {classifier_width}, metadata defines "
                f"{len(self.features)} features"
            )

    def supports_line(self, line_name: str) -> bool:
        """Return whether the deployed classifier was trained for a line."""
        normalized_line = str(line_name).replace("line_", "")
        return normalized_line in self.line_map

    def record_observation(self, obs: Any) -> None:
        """Record each simulator step once, including the warm-up period."""
        step = int(getattr(obs, "current_step", -1))
        if step == self.last_recorded_step:
            return
        self.history.append(ObservationHistoryEntry.from_observation(obs))
        self.last_recorded_step = step

    def _failure_probability(self, features: pd.DataFrame) -> float:
        probabilities = np.asarray(self.classifier.predict_proba(features))
        classes = np.asarray(getattr(self.classifier, "classes_", [0, 1]))
        matches = np.where(classes == 1)[0]
        if len(matches) != 1:
            raise ValueError("Failure classifier does not expose class 1")
        return float(probabilities[0, matches[0]])

    def _explain_prediction(
        self,
        line: str,
        row: Dict[str, Any],
        failure_prediction: int,
    ) -> Dict[str, Any]:
        """Best-effort explanation that never replaces the HGB prediction."""
        unavailable = {
            "explanation": None,
            "rule_prediction": None,
            "rule_agrees_with_forecast": None,
        }
        explainer = getattr(self, "rule_explainer", None)
        if explainer is None or line not in explainer.available_lines:
            LOGGER.warning("No explanatory rule is available for line %s", line)
            return unavailable
        try:
            explanation = explainer.explain(line, row)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            LOGGER.warning("Explanation failed for line %s: %s", line, exc)
            return unavailable
        return {
            "explanation": explanation.text,
            "rule_prediction": explanation.prediction,
            "rule_agrees_with_forecast": (
                explanation.prediction == failure_prediction
            ),
        }

    def _forecast_context(self, env: Any, obs: Any) -> Dict[str, Any]:
        """Build the common t+12 operating state used by all contingencies."""
        self.record_observation(obs)
        x_t12 = get_features_with_history(list(self.history), obs)
        mean_prediction = np.asarray(
            self.mean_model.predict([x_t12])[0], dtype=float
        )
        variance_prediction = np.asarray(
            self.aleatoric_model.predict([x_t12])[0], dtype=float
        )
        n_load = int(env.n_load)
        n_gen = int(env.n_gen)
        expected_outputs = 2 * n_load + n_gen
        if mean_prediction.size != expected_outputs:
            raise ValueError(
                "Failure forecast artifact is incompatible with this grid: "
                f"expected {expected_outputs} outputs, got {mean_prediction.size}"
            )

        load_p = mean_prediction[:n_load]
        load_q = mean_prediction[n_load:2 * n_load]
        gen_p = np.clip(
            mean_prediction[2 * n_load:],
            np.asarray(env.gen_pmin, dtype=float),
            np.asarray(env.gen_pmax, dtype=float),
        )
        sigma = np.sqrt(
            np.expm1(np.clip(variance_prediction, 0.0, None)) + 1e-12
        )
        injection = {
            "load_p": load_p,
            "load_q": load_q,
            "prod_p": gen_p,
            "prod_v": np.asarray(obs.gen_v, dtype=float),
        }
        _, forecast_failed = _simulate_forecast(obs, injection)
        return {
            "current": _grid_stats(obs),
            "obs": obs,
            "injection": injection,
            "forecast_failed": forecast_failed,
            "sigma": sigma,
            "n_load": n_load,
        }

    def _predict_line(
        self,
        env: Any,
        line_name: str,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        normalized_line = str(line_name).replace("line_", "")
        if normalized_line not in self.line_map:
            raise ValueError(f"Unknown line for failure classifier: {line_name!r}")

        # Same labelling as the training data (RL_agent_failure_forecast): a
        # grid that fails before or at the line disconnection is a failure,
        # without asking the classifier, which was trained on the other cases.
        if context["forecast_failed"]:
            return self._certain_failure(
                normalized_line,
                "forecast_failed_before_contingency",
                "The forecast grid state one hour ahead has no power flow "
                "solution, even before this line is lost.",
            )
        contingency_obs, contingency_failed = _simulate_forecast(
            context["obs"], context["injection"], _line_id(env, line_name)
        )
        if contingency_failed:
            return self._certain_failure(
                normalized_line,
                "line_disconnection_blackout",
                f"Losing line {normalized_line} in the forecast grid state one "
                "hour ahead leads to a blackout.",
            )
        current = context["current"]
        scenario = _grid_stats(contingency_obs)
        sigma = context["sigma"]
        n_load = context["n_load"]
        sum_gen = current["sum_gen_p"]
        row = {
            "line_id_encoded": self.line_map[normalized_line],
            **current,
            "load_gen_ratio": current["sum_load_p"] / (sum_gen + 1e-6),
            **{f"fcast_{key}": value for key, value in scenario.items()},
            "aleatoric_load_p_mean": float(np.mean(sigma[:n_load])),
            "aleatoric_load_q_mean": float(np.mean(sigma[n_load:2 * n_load])),
            "aleatoric_gen_p_mean": float(np.mean(sigma[2 * n_load:])),
            # The deployed classifier was trained to accept missing optional ENN
            # values, so the simulator does not need to load a second model.
            "epistemic_before": float("nan"),
            "epistemic_after": float("nan"),
        }
        classifier_input = pd.DataFrame([
            {feature: row.get(feature, np.nan) for feature in self.features}
        ])
        probability = self._failure_probability(classifier_input)
        failure_prediction = int(probability >= self.threshold)
        return {
            "failure_reason": "classifier",
            "failure_prediction": failure_prediction,
            "failure_probability": round(probability, 3),
            "failure_probability_pct": round(probability * 100.0, 1),
            "forecast_horizon_steps": int(HORIZON_STEPS),
            "forecast_horizon_minutes": int(HORIZON_STEPS * STEP_MINUTES),
            "line": normalized_line,
            **self._explain_prediction(
                normalized_line, row, failure_prediction
            ),
        }

    @staticmethod
    def _certain_failure(line: str, reason: str, explanation: str) -> Dict[str, Any]:
        """Result for a contingency whose simulation already fails."""
        return {
            "failure_reason": reason,
            "failure_prediction": 1,
            "failure_probability": 1.0,
            "failure_probability_pct": 100.0,
            "forecast_horizon_steps": int(HORIZON_STEPS),
            "forecast_horizon_minutes": int(HORIZON_STEPS * STEP_MINUTES),
            "line": line,
            "explanation": explanation,
            "rule_prediction": None,
            "rule_agrees_with_forecast": None,
        }

    def predict(self, env: Any, obs: Any, line_name: str) -> Dict[str, Any]:
        """Forecast failure for the line involved in the current overload."""
        return self._predict_line(env, line_name, self._forecast_context(env, obs))

    def predict_many(
        self,
        env: Any,
        obs: Any,
        line_names: Optional[Sequence[str]] = None,
    ) -> list[Dict[str, Any]]:
        """Return one HGB result per line from one common forecast state."""
        lines = list(line_names) if line_names is not None else list(self.line_map)
        context = self._forecast_context(env, obs)
        return [self._predict_line(env, line, context) for line in lines]


def build_failure_forecast_event(
    context_date: dt.datetime,
    forecasts: Sequence[Dict[str, Any]],
    parent_event_id: str,
    line_name: str,
    img_b64: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one event containing failure probabilities for every line."""
    failure_forecasts = {
        str(forecast["line"]).replace("line_", ""): {
            "failure_probability": float(forecast["failure_probability"]),
            "failure_probability_pct": float(forecast["failure_probability_pct"]),
            "failure_prediction": int(forecast["failure_prediction"]),
            "explanation": forecast.get("explanation"),
            "rule_prediction": (
                None
                if forecast.get("rule_prediction") is None
                else int(forecast["rule_prediction"])
            ),
            "rule_agrees_with_forecast": (
                None
                if forecast.get("rule_agrees_with_forecast") is None
                else bool(forecast["rule_agrees_with_forecast"])
            ),
        }
        for forecast in forecasts
    }

    event_data = {
        "event_type": "anticipation",
        # InteractiveAI currently de-duplicates PowerGrid events by data.line.
        # Keep the forecast distinct from its overload parent.
        "line": f"failure_forecast:{line_name}",
        "kpis": {
            "trigger_line": str(line_name).replace("line_", ""),
            "forecast_horizon_steps": int(HORIZON_STEPS),
            "forecast_horizon_minutes": int(HORIZON_STEPS * STEP_MINUTES),
            "failure_forecasts": failure_forecasts,
        },
    }
    if img_b64 is not None:
        event_data["event_context"] = img_b64

    return {
        "criticality": "HIGH",
        "title": "Predicted probability of failure by line",
        "description": (
            f"One-hour-ahead predicted probabilities of failure triggered by overload on "
            f"line {line_name}."
        ),
        "start_date": f"{context_date}",
        "end_date": f"{context_date + dt.timedelta(minutes=5)}",
        "parent_event_id": str(parent_event_id),
        "data": event_data,
        "use_case": "PowerGrid",
        "is_active": False,
    }
