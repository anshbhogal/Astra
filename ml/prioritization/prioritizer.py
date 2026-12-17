"""Binary Classification Test Prioritizer (XGBoost / RandomForest)."""

import hashlib
import hmac
import logging
import os
import re
import uuid
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from typing import List, Dict, Any, Optional
import xgboost as xgb
from sklearn.ensemble import RandomForestClassifier

from ml.common.schemas import PrioritizedItem, RankingStrategy
from ml.prioritization.baseline import HeuristicPrioritizerBaseline

logger = logging.getLogger("astra.ml.prioritizer")

_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_DEV_FALLBACK_MODEL_SIGNING_KEY = "astra-dev-model-signing-key-not-for-production-2026"


def _get_model_signing_key() -> bytes:
    """Resolve HMAC-SHA256 signing key (MODEL_SIGNING_KEY env / Settings).

    NOTE: In production, ``model_dir`` MUST NOT be writable by the web process.
    """
    env_key = os.environ.get("MODEL_SIGNING_KEY", "").strip()
    if env_key:
        return env_key.encode("utf-8")
    try:
        from app.core.config import settings
        return settings.get_effective_model_signing_key()
    except Exception:
        env = (os.environ.get("ENVIRONMENT") or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            return _DEV_FALLBACK_MODEL_SIGNING_KEY.encode("utf-8")
        raise ValueError("MODEL_SIGNING_KEY must be set in non-development environments.")

FEATURE_COLUMNS = [
    "historical_failure_rate_prev",
    "recent_failure_rate_5runs",
    "transition_entropy_prev",
    "avg_latency_prev_ms",
    "latency_std_prev_ms",
    "category_severity_weight",
]


class XGBoostTestPrioritizer:
    def __init__(self, model_dir: str = "ml/models"):
        self.model_dir = model_dir
        os.makedirs(self.model_dir, exist_ok=True)
        self.model: Optional[Any] = None
        self.is_trained: bool = False
        self.algorithm: str = "XGBClassifier"
        self.active_feature_columns: List[str] = list(FEATURE_COLUMNS)

    def train(
        self,
        train_df: pd.DataFrame,
        hyperparameters: Optional[Dict[str, Any]] = None,
        feature_columns: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Trains XGBClassifier or RandomForestClassifier on leakage-free training feature DataFrames.
        Supports hyperparameter tuning and feature selection for validation/ablation studies.
        """
        if train_df.empty or len(train_df) < 10:
            return {"status": "INSUFFICIENT_DATA", "sample_count": len(train_df)}

        cols = list(feature_columns) if feature_columns else list(FEATURE_COLUMNS)
        self.active_feature_columns = cols

        X = train_df[cols].fillna(0.0)
        y = train_df["target_failed"].astype(int)

        # Require at least one positive and one negative sample
        if len(y.unique()) < 2:
            return {"status": "SINGLE_CLASS_ONLY", "sample_count": len(train_df)}

        xgb_params = {
            "n_estimators": 100,
            "max_depth": 4,
            "learning_rate": 0.05,
            "subsample": 0.8,
            "random_state": 42,
            "eval_metric": "logloss",
        }
        if hyperparameters:
            xgb_params.update(hyperparameters)

        try:
            self.model = xgb.XGBClassifier(**xgb_params)
            self.model.fit(X, y)
            self.algorithm = "XGBClassifier"
        except Exception:
            # Fallback to RandomForest if XGBoost fails or is missing C libraries
            rf_params = {
                "n_estimators": xgb_params.get("n_estimators", 100),
                "max_depth": xgb_params.get("max_depth", 4),
                "random_state": 42,
            }
            self.model = RandomForestClassifier(**rf_params)
            self.model.fit(X, y)
            self.algorithm = "RandomForestClassifier"

        self.is_trained = True

        # Extract feature importances
        feature_importances = {}
        if hasattr(self.model, "feature_importances_"):
            for col, imp in zip(cols, self.model.feature_importances_):
                feature_importances[col] = float(np.round(imp, 4))

        return {
            "status": "TRAINED",
            "algorithm": self.algorithm,
            "sample_count": len(train_df),
            "feature_importances": feature_importances,
            "hyperparameters": xgb_params,
            "feature_columns": cols,
        }

    def _resolve_model_path(self, project_id: str, version: str) -> Path:
        try:
            canon_pid = str(uuid.UUID(str(project_id)))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid UUID project_id for ML model path: {project_id!r}") from exc

        ver_str = str(version or "")
        if not _VERSION_RE.match(ver_str) or ".." in ver_str:
            raise ValueError(f"Invalid model version string: {version!r}")

        base_dir = Path(self.model_dir).resolve()
        candidate = (base_dir / f"prioritizer_{canon_pid}_{ver_str}.joblib").resolve()
        if not candidate.is_relative_to(base_dir):
            raise ValueError("Model artifact path escapes model_dir")
        return candidate

    def save_model(self, project_id: str, version: str = "v1.0") -> str:
        """Serializes model weights to disk via joblib with an HMAC-SHA256 integrity sidecar.

        Security boundary: ``model_dir`` must not be writable by the web process in production.
        """
        if not self.is_trained or self.model is None:
            raise ValueError("Cannot save un-trained model.")

        target_path = self._resolve_model_path(project_id, version)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(
            {
                "model": self.model,
                "algorithm": self.algorithm,
                "feature_columns": list(self.active_feature_columns),
            },
            target_path,
        )
        signing_key = _get_model_signing_key()
        mac_hex = hmac.new(signing_key, target_path.read_bytes(), hashlib.sha256).hexdigest()
        sidecar_path = Path(f"{target_path}.hmac")
        sidecar_path.write_text(mac_hex, encoding="ascii")
        legacy_sha = Path(f"{target_path}.sha256")
        if legacy_sha.exists():
            legacy_sha.unlink(missing_ok=True)
        return str(target_path)

    def load_model(self, project_id: str, version: str = "v1.0") -> bool:
        """Verifies UUID/version path jail and HMAC-SHA256 sidecar before loading serialized model."""
        target_path = self._resolve_model_path(project_id, version)
        sidecar_path = Path(f"{target_path}.hmac")
        if not target_path.is_file() or not sidecar_path.is_file():
            return False

        try:
            signing_key = _get_model_signing_key()
            expected_mac = sidecar_path.read_text(encoding="ascii").strip().lower()
            actual_mac = hmac.new(signing_key, target_path.read_bytes(), hashlib.sha256).hexdigest().lower()
            if not expected_mac or not hmac.compare_digest(actual_mac, expected_mac):
                logger.warning("ML model HMAC verification failed for %s; refusing joblib.load", target_path.name)
                return False
            data = joblib.load(target_path)
            self.model = data["model"]
            self.algorithm = data.get("algorithm", "XGBClassifier")
            if isinstance(data.get("feature_columns"), list) and data["feature_columns"]:
                self.active_feature_columns = list(data["feature_columns"])
            self.is_trained = True
            return True
        except Exception:
            return False

    def predict_priorities(
        self,
        features_df: pd.DataFrame,
        strategy: str = RankingStrategy.BALANCED.value,
    ) -> List[PrioritizedItem]:
        """
        Generates binary classification failure probabilities predict_proba()[:, 1]
        and ranks tests according to the selected strategy. Fallbacks to heuristic if un-trained.
        """
        if features_df.empty:
            return []

        if not self.is_trained or self.model is None:
            return HeuristicPrioritizerBaseline.rank_heuristic(features_df, strategy=strategy)

        cols = getattr(self, "active_feature_columns", FEATURE_COLUMNS)
        X = features_df[cols].fillna(0.0)

        try:
            probs = self.model.predict_proba(X)[:, 1]
        except Exception:
            return HeuristicPrioritizerBaseline.rank_heuristic(features_df, strategy=strategy)

        items = []
        for idx, row in features_df.reset_index(drop=True).iterrows():
            prob = float(probs[idx])
            cost_ms = max(1.0, float(row.get("avg_latency_prev_ms", 100.0)))
            sev = float(row.get("category_severity_weight", 0.5))

            if strategy == RankingStrategy.RISK_FIRST.value:
                score = prob
                rationale = f"ML {self.algorithm} failure probability {prob*100:.1f}%"
            elif strategy == RankingStrategy.FAST_FEEDBACK.value:
                score = prob / (cost_ms / 1000.0 + 0.1)
                rationale = f"ML probability {prob*100:.1f}% prioritized for fast latency ({cost_ms:.0f}ms)"
            elif strategy == RankingStrategy.SEVERITY_FIRST.value:
                score = prob * sev
                rationale = f"ML probability {prob*100:.1f}% weighted by severity {sev:.2f}"
            else:  # BALANCED
                score = (prob * sev) / (cost_ms / 1000.0 + 0.5)
                rationale = f"ML probability {prob*100:.1f}%, severity {sev:.2f}, latency {cost_ms:.0f}ms"

            items.append({
                "test_case_id": str(row["test_case_id"]),
                "failure_probability": float(np.round(prob, 4)),
                "execution_cost_ms": float(np.round(cost_ms, 2)),
                "severity_weight": float(np.round(sev, 2)),
                "priority_score": float(np.round(score, 4)),
                "strategy": strategy,
                "rationale": rationale,
            })

        items.sort(key=lambda x: x["priority_score"], reverse=True)

        results = []
        for rank, item in enumerate(items, start=1):
            results.append(
                PrioritizedItem(
                    test_case_id=item["test_case_id"],
                    failure_probability=item["failure_probability"],
                    execution_cost_ms=item["execution_cost_ms"],
                    severity_weight=item["severity_weight"],
                    priority_score=item["priority_score"],
                    rank_order=rank,
                    strategy=item["strategy"],
                    rationale=item["rationale"],
                )
            )

        return results
