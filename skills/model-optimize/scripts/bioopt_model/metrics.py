"""Framework-neutral prediction gates and supervised quality metrics."""

from zipfile import BadZipFile

import numpy as np


class UndefinedScore(ValueError):
    """The requested statistic is undefined on these observations."""


def names(array, name, size, unique=True):
    if array.dtype.kind == "S":
        array = np.char.decode(array, "utf-8")
    if array.shape != (size,) or array.dtype.kind != "U":
        raise ValueError(f"{name} must be a one-dimensional array of {size} strings")
    values = array.tolist()
    if any(not v.strip() for v in values) or (unique and len(set(values)) != len(values)):
        raise ValueError(f"invalid empty or repeated {name}")
    return values


def numeric(values):
    if (values.ndim < 1 or values.size == 0 or values.dtype.kind not in "iufb"
            or not np.isfinite(values).all()):
        raise ValueError("values must be a nonempty, finite, real numeric tensor with a sample axis")


def load_predictions(path):
    try:
        with np.load(path, allow_pickle=False) as archive:
            values = archive["values"]
            numeric(values)
            ids = names(archive["ids"], "ids", len(values))
            outputs = None
            if "outputs" in archive:
                if values.ndim < 2:
                    raise ValueError("named outputs require an explicit output axis")
                outputs = names(archive["outputs"], "outputs", values.shape[-1])
            groups = names(archive["groups"], "groups", len(values), unique=False) if "groups" in archive else None
    except (OSError, KeyError, TypeError, ValueError, BadZipFile, EOFError) as exc:
        raise ValueError(f"cannot read prediction archive {path}: {exc}") from exc
    return ids, values, outputs, groups


def binary_auc(labels, scores):
    if not np.isin(labels, (0, 1)).all():
        raise ValueError("AUROC requires binary 0/1 targets")
    positives = labels == 1
    n, m = int(positives.sum()), int((~positives).sum())
    if not n or not m:
        raise UndefinedScore("AUROC requires both classes in the evaluation fold")
    # Mann–Whitney U, assigning the average rank to tied predictions.
    ordered = np.argsort(scores, kind="stable")
    _, starts, counts = np.unique(scores[ordered], return_index=True, return_counts=True)
    ranks = np.repeat(starts + (counts + 1) / 2.0, counts)
    return float((ranks[positives[ordered]].sum() - n * (n + 1) / 2) / (n * m))


def pearson(labels, scores):
    def centered(values):
        values = values.astype(np.longdouble)
        scale = np.max(np.abs(values))
        if scale:
            values = values / scale
        values = values - values.mean()
        norm = np.linalg.norm(values)
        if norm == 0:
            raise UndefinedScore("Pearson correlation is undefined for a constant vector")
        return values / norm
    return float(np.clip(np.dot(centered(labels), centered(scores)), -1, 1))


def group_means(values, inverse, counts):
    """Average each prediction column over the observations of each group."""
    columns = np.asarray(values, dtype=np.longdouble).reshape(len(values), -1)
    means = np.zeros((len(counts), columns.shape[1]), dtype=np.longdouble)
    with np.errstate(over="ignore", invalid="ignore"):
        np.add.at(means, inverse, columns)
        means /= counts[:, None]
    # Even finite predictions can overflow when summed before division.
    for group, column in np.argwhere(~np.isfinite(means)):
        observations = columns[inverse == group, column]
        scale = np.max(np.abs(observations))
        means[group, column] = (observations / scale).mean() * scale
    return means


def quality(metric, targets, values, groups=None):
    numeric(targets)
    numeric(values)
    if targets.shape != values.shape or values.ndim not in (1, 2):
        raise ValueError("quality gates require matching (samples,) or (samples, outputs) tensors")
    y = targets.reshape(len(targets), -1)
    x = values.reshape(y.shape)
    if groups is not None:
        if len(groups) != len(y):
            raise ValueError("group count differs from sample count")
        _, first, inverse, counts = np.unique(groups, return_index=True, return_inverse=True, return_counts=True)
        if not np.array_equal(y, y[first][inverse]):
            raise ValueError("group-level scoring requires one target value per group and output")
        x, y = group_means(x, inverse, counts), y[first]
    scorer = {"auroc": binary_auc, "pearson": pearson}[metric]
    return [scorer(label, score) for label, score in zip(y.T, x.T)]


def cluster_interval(metric, y, scores, groups, unit, repeats, seed):
    """Percentile interval for a frozen predictor, resampling independent groups."""
    _, first, inverse, counts = np.unique(groups, return_index=True, return_inverse=True, return_counts=True)
    members = np.split(np.argsort(inverse, kind="stable"), np.cumsum(counts)[:-1])
    if unit == "group":
        # quality() already checked label consistency within each group.
        y = y[first]
        scores = group_means(scores, inverse, counts)[:, 0]
    rng = np.random.default_rng(seed)
    samples = []
    scorer = {"auroc": binary_auc, "pearson": pearson}[metric]
    for _ in range(repeats):
        draw = rng.integers(len(first), size=len(first))
        rows = draw if unit == "group" else np.concatenate([members[i] for i in draw])
        try:
            samples.append(scorer(y[rows], scores[rows]))
        except UndefinedScore:
            continue
    interval = (np.percentile(samples, [2.5, 97.5]).tolist()
                if len(first) >= 2 and len(samples) >= 2 else None)
    return {"method": "group percentile bootstrap", "level": 0.95, "groups": len(first), "seed": seed,
            "requested": repeats, "defined": len(samples), "interval": interval}


def validate_drop(metric, drop):
    limit = {"auroc": 1, "pearson": 2}[metric]
    if type(drop) not in (float, int) or not 0 <= drop <= limit:
        raise ValueError(f"max_drop for {metric} must be finite and in [0, {limit}]")


def gate(expected, actual, metric=None, max_drop=None, targets=None, groups=None):
    numeric(expected)
    numeric(actual)
    if expected.shape != actual.shape:
        return {"passed": False, "reason": "prediction shapes differ"}
    if metric is None:
        if expected.dtype != actual.dtype:
            return {"passed": False, "mode": "exact", "reason": "prediction dtypes differ"}
        same = expected.tobytes(order="C") == actual.tobytes(order="C")
        return {"passed": same, "mode": "exact", "reason": "identical" if same else "prediction bits differ"}
    validate_drop(metric, max_drop)
    baseline = quality(metric, targets, expected, groups)
    try:
        candidate = quality(metric, targets, actual, groups)
    except UndefinedScore as exc:
        return {"passed": False, "mode": metric, "baseline": baseline, "reason": str(exc)}
    drops = [a - b for a, b in zip(baseline, candidate)]
    return {"passed": all(drop <= max_drop for drop in drops), "mode": metric, "baseline": baseline,
            "candidate": candidate, "drop": drops, "max_drop": max_drop}


def compare(expected_path, actual_path, targets_path=None, metric=None, max_drop=None, unit="sample"):
    if metric is None:
        if targets_path is not None or max_drop is not None or unit != "sample":
            raise ValueError("a statistical gate requires --metric, --targets and --max-drop together")
    else:
        if targets_path is None:
            raise ValueError("a statistical gate requires independent --targets")
        validate_drop(metric, max_drop)
    ids, expected, outputs, _ = load_predictions(expected_path)
    other_ids, actual, other_outputs, _ = load_predictions(actual_path)
    if set(ids) != set(other_ids) or outputs != other_outputs:
        return {"passed": False, "reason": "sample IDs or output names differ"}
    indices = {sample: i for i, sample in enumerate(other_ids)}
    actual = actual[[indices[sample] for sample in ids]]
    targets = groups = None
    if targets_path is not None:
        label_ids, values, target_outputs, label_groups = load_predictions(targets_path)
        if set(ids) != set(label_ids) or outputs != target_outputs:
            raise ValueError("independent targets do not cover the same samples and outputs")
        indices = {sample: i for i, sample in enumerate(label_ids)}
        order = [indices[sample] for sample in ids]
        targets = values[order]
        if unit == "group":
            if label_groups is None:
                raise ValueError("group scoring requires groups in the independent targets archive")
            groups = np.asarray(label_groups)[order]
    return {**gate(expected, actual, metric, max_drop, targets, groups), "samples": len(ids),
            "scoring_units": len(set(groups)) if groups is not None else len(ids), "unit": unit}
