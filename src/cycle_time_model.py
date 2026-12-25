"""Predict an operation's duration and explain the prediction (SHAP).

Scored on orders the model never saw, and compared with the plain per-operation median.
If it does not beat that baseline, the result says so.
"""

from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd
import shap
import sklearn
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import GroupKFold

MODEL = "RandomForestRegressor"
MIN_ORDERS, MIN_EVENTS, MAX_EVENTS, SEED = 30, 200, 60_000, 42
# Only things known before the operation starts. End time and duration columns would leak the answer.
CATEGORIES = ("activity", "machine_id", "operator_id", "product_family")
LABELS = {"activity": "Operation", "machine_id": "Machine", "operator_id": "Operator", "product_family": "Product",
          "quantity": "Quantity", "position": "Position in order", "hour": "Start hour", "weekday": "Weekday"}


def _features(events: pd.DataFrame) -> pd.DataFrame:
    table = pd.DataFrame(index=events.index)
    for column in CATEGORIES:
        if column in events.columns and events[column].nunique(dropna=True) > 1:
            table[column] = events[column].astype(str)
    if "quantity" in events.columns and events["quantity"].nunique() > 1:
        table["quantity"] = pd.to_numeric(events["quantity"], errors="coerce").fillna(-1)
    order = events.sort_values(["case_id", "start_time"], kind="stable")
    table["position"] = order.groupby("case_id", sort=False).cumcount().reindex(events.index)
    start = events["start_time"]
    table["hour"] = start.dt.hour
    table["weekday"] = start.dt.dayofweek
    return table


def _scores(actual: np.ndarray, predicted: np.ndarray) -> dict:
    error = actual - predicted
    spread = ((actual - actual.mean()) ** 2).sum()
    # Rounded: parallel trees are summed in varying order, which moves the last digits.
    return {"mae": round(float(np.abs(error).mean()), 6), "rmse": round(float(np.sqrt((error ** 2).mean())), 6),
            "r2": round(float(1 - (error ** 2).sum() / spread), 6) if spread else None}


def train(events: pd.DataFrame) -> dict:
    data = events.dropna(subset=["duration_minutes", "start_time", "activity", "case_id"]).reset_index(drop=True)
    orders = data["case_id"].nunique()
    if orders < MIN_ORDERS or len(data) < MIN_EVENTS:
        return {"status": "NOT_TRAINED", "reason": f"A model needs at least {MIN_ORDERS} orders and {MIN_EVENTS} events. "
                                                   f"This log has {orders} orders and {len(data)} events."}
    note = []
    if len(data) > MAX_EVENTS:
        chosen = np.random.default_rng(SEED).permutation(data["case_id"].unique())
        sizes = data.groupby("case_id").size()
        keep = chosen[np.cumsum(sizes.loc[chosen].to_numpy()) <= MAX_EVENTS]
        data = data[data["case_id"].isin(keep)].reset_index(drop=True)
        note.append(f"Trained on a random sample of {len(keep)} whole orders ({len(data)} events).")
    features = _features(data)
    target = data["duration_minutes"].to_numpy(float)
    groups = data["case_id"].astype(str)

    predicted, baseline = np.zeros(len(data)), np.zeros(len(data))
    folds = []
    for train_at, test_at in GroupKFold(5, shuffle=True, random_state=SEED).split(features, target, groups):
        # Category codes come from the training part; unseen values get -1.
        codes = {c: {v: i for i, v in enumerate(features[c].iloc[train_at].unique())}
                 for c in features.columns if c in CATEGORIES}
        matrix = features.assign(**{c: features[c].map(m).fillna(-1) for c, m in codes.items()}).to_numpy(float)
        model = RandomForestRegressor(n_estimators=100, min_samples_leaf=5, max_features=0.8, max_samples=None,
                                      random_state=SEED, n_jobs=-1)
        model.fit(matrix[train_at], target[train_at])
        predicted[test_at] = model.predict(matrix[test_at])
        medians = data.iloc[train_at].groupby("activity")["duration_minutes"].median()
        baseline[test_at] = data["activity"].iloc[test_at].map(medians).fillna(np.median(target[train_at]))
        folds.append(float(np.abs(target[test_at] - predicted[test_at]).mean()))
        last = (model, matrix, test_at)

    model_scores, base_scores = _scores(target, predicted), _scores(target, baseline)
    gain = (base_scores["mae"] - model_scores["mae"]) / base_scores["mae"] * 100 if base_scores["mae"] else 0.0
    # Explain the last fold's model on orders it was not trained on.
    model, matrix, test_at = last
    sample = np.random.default_rng(SEED).choice(test_at, min(200, len(test_at)), replace=False)
    explainer = shap.TreeExplainer(model)
    values = np.asarray(explainer.shap_values(matrix[sample], check_additivity=False))
    base = float(np.ravel(explainer.expected_value)[0])
    importance = np.abs(values).mean(axis=0)
    names = list(features.columns)
    order = np.argsort(-importance)
    errors = np.abs(target[sample] - model.predict(matrix[sample]))
    examples = []
    for position in np.argsort(-errors)[:2].tolist() + np.argsort(errors)[:2].tolist():
        row = sample[position]
        top = np.argsort(-np.abs(values[position]))[:4]
        examples.append({
            "order": str(data["case_id"].iloc[row]), "operation": str(data["activity"].iloc[row]),
            "actual": float(target[row]), "predicted": float(model.predict(matrix[row:row + 1])[0]), "base": base,
            "contributions": [{"feature": LABELS[names[i]], "value": str(features[names[i]].iloc[row]),
                               "minutes": float(values[position][i])} for i in top],
        })
    digest = hashlib.sha256(pd.util.hash_pandas_object(data[["case_id", "activity", "duration_minutes"]]).values.tobytes())
    return {
        "status": "TRAINED", "model": MODEL, "version": f"sklearn {sklearn.__version__}, shap {shap.__version__}, seed {SEED}",
        "data_fingerprint": digest.hexdigest()[:16], "events": len(data), "orders": int(data["case_id"].nunique()),
        "features": [LABELS[n] for n in names], "validation": "5-fold cross-validation, split by order",
        "model_scores": model_scores, "baseline_scores": base_scores, "baseline": "median duration of the same operation",
        "improvement_pct": gain, "fold_mae": folds,
        "verdict": (f"The model's average error is {gain:.0f}% lower than the operation median." if gain >= 5 else
                    "The model does not clearly beat the operation median. Use the median; these features "
                    "do not explain the remaining variation."),
        "importance": [{"feature": LABELS[names[i]], "mean_abs_shap_minutes": float(importance[i])} for i in order],
        "examples": examples,
        "limitations": note + [
            "SHAP shows what the model used, not what causes a duration.",
            "Predictions apply to conditions like those in this log.",
        ],
    }
