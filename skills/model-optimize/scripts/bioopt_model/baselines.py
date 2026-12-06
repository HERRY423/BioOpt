"""Frozen train-only constant and least-squares predictors for supervised studies."""

import numpy as np

from .metrics import ConditionDonorMeans, group_means, probabilities, units


def fit(x, y, groups):
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64).reshape(len(x), -1)
    if isinstance(groups, ConditionDonorMeans):
        x, y = groups.means(x).astype(np.float64), groups.means(y).astype(np.float64)
    elif groups is not None:
        _, first, inv, sizes = np.unique(groups, return_index=True, return_inverse=True, return_counts=True)
        x = group_means(x, inv, sizes).astype(np.float64)
        y = y[first]
    mean_x, mean_y = x.mean(axis=0), y.mean(axis=0)
    coef = np.linalg.lstsq(x - mean_x, y - mean_y, rcond=None)[0]
    return {"linear_coef": coef, "linear_intercept": mean_y - mean_x @ coef, "target_mean": mean_y}


def predictions(params, x, y):
    x = np.asarray(x, dtype=np.float64)
    linear = (x @ params["linear_coef"] + params["linear_intercept"]).reshape(y.shape)
    constant = np.broadcast_to(params["target_mean"], (len(y), params["target_mean"].size)).reshape(y.shape)
    return {"mean": constant, "linear": linear}


def check(params, x, y, candidate, groups, task, margin):
    values = predictions(params, x, y)
    constant, linear = values["mean"], values["linear"]
    if task == "binary":
        linear = np.clip(linear, 0, 1)
        candidate = probabilities(candidate, "logits")
    def loss(output):
        targets, values = units(y, output, groups)
        mse = np.mean((targets.astype(np.float64) - values)**2, axis=0)
        scores = mse if task == "binary" else np.sqrt(mse)
        if not np.all(np.isfinite(scores)):
            raise ValueError("nonfinite simple baseline loss")
        return scores.astype(float)
    const_loss, linear_loss, model_loss = map(loss, (constant, linear, candidate))
    gain = np.minimum(const_loss, linear_loss) - model_loss
    return {"metric": "brier" if task == "binary" else "rmse", "mean": const_loss.tolist(),
            "linear": linear_loss.tolist(), "candidate": model_loss.tolist(), "minimum_gain": margin,
            "passed": bool(np.all((gain > 0) & (gain >= margin)))}
