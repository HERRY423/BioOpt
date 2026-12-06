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


class ConditionDonorMeans:
    """One equally weighted absolute expression profile per condition and donor."""

    def __init__(self, conditions, donors):
        conditions = names(np.asarray(conditions), "conditions", len(conditions), unique=False)
        donors = names(np.asarray(donors), "donors", len(conditions), unique=False)
        pairs, inverse, self.counts = np.unique(np.column_stack([conditions, donors]), axis=0,
                                                return_inverse=True, return_counts=True)
        self.inverse = inverse.reshape(-1)
        self.conditions, self.donors = pairs.T

    def means(self, values):
        return group_means(values, self.inverse, self.counts)


def probabilities(values, space):
    values = np.asarray(values, dtype=np.longdouble)
    if space == "probability":
        if np.any((values < 0) | (values > 1)):
            raise ValueError("declared probabilities must lie in [0, 1]")
        return values
    if space != "logits":
        raise ValueError("prediction space must be logits or probability")
    z = np.exp(-np.abs(values))
    return np.where(values >= 0, 1 / (1 + z), z / (1 + z))


def units(targets, values, groups):
    numeric(targets)
    numeric(values)
    if targets.shape != values.shape or values.ndim not in (1, 2):
        raise ValueError("quality gates require matching (samples,) or (samples, outputs) tensors")
    y = targets.reshape(len(targets), -1)
    x = values.reshape(y.shape)
    if isinstance(groups, ConditionDonorMeans):
        return groups.means(y), groups.means(x)
    if groups is not None:
        if len(groups) != len(y):
            raise ValueError("group count differs from sample count")
        _, first, inverse, counts = np.unique(groups, return_index=True, return_inverse=True, return_counts=True)
        if not np.array_equal(y, y[first][inverse]):
            raise ValueError("group-level scoring requires one target value per group and output")
        x, y = group_means(x, inverse, counts), y[first]
    return y, x


def quality(metric, targets, values, groups=None, prediction_space=None, *, allow_constant_targets=False):
    if metric == "auroc" and prediction_space and (groups is not None or prediction_space == "probability"):
        values = probabilities(values, prediction_space)
    y, x = units(targets, values, groups)
    scorer = {"auroc": binary_auc, "pearson": pearson}[metric]
    return [None if allow_constant_targets and metric == "pearson" and np.all(label == label[0])
            else scorer(label, score) for label, score in zip(y.T, x.T)]


def additional_scores(metric, targets, values, groups, space):
    if metric == "pearson":
        y, x = units(targets, values, groups)
        delta = np.abs(x.astype(np.longdouble) - y.astype(np.longdouble))
        scale = np.max(delta, axis=0)
        rmse = scale * np.sqrt(np.mean((delta / np.where(scale, scale, 1))**2, axis=0))
        if not np.isfinite(rmse.astype(np.float64)).all():
            raise UndefinedScore("RMSE exceeds the reportable range")
        return {"rmse": rmse.astype(float).tolist()}
    y, prob = units(targets, probabilities(values, space), groups)
    _, ranking = units(targets, values if groups is None else probabilities(values, space), groups)
    result = {"average_precision": [], "brier": [], "ece": []}
    for target, p, scores in zip(y.T, prob.T, ranking.T):
        order = np.argsort(-scores.astype(np.longdouble), kind="stable")
        ranked, labels = scores[order], target[order]
        ends = np.r_[np.flatnonzero(ranked[1:] != ranked[:-1]), len(labels)-1]
        tp = np.cumsum(labels, dtype=np.float64)[ends]
        if not tp[-1]:
            raise UndefinedScore("average precision requires positives")
        ap = np.sum(np.diff(np.r_[0, tp]) * tp / (ends + 1)) / tp[-1]
        bins = np.minimum((p * 10).astype(int), 9)
        residual = np.bincount(bins, weights=(p - target).astype(float), minlength=10)
        result["average_precision"].append(float(ap))
        result["brier"].append(float(np.mean((p - target)**2)))
        result["ece"].append(float(np.abs(residual).sum() / len(p)))
    return result


def tolerances(metric, max_drop, limits):
    allowed = {"rmse": 0.0} if metric == "pearson" else dict.fromkeys(("average_precision", "brier", "ece"), max_drop)
    if not isinstance(limits, dict) or limits.keys() - allowed.keys():
        raise ValueError(f"unknown quality tolerances for {metric}")
    for key, v in limits.items():
        if type(v) not in (int, float) or not np.isfinite(v) or v < 0 or (key != "rmse" and v > 1):
            raise ValueError(f"invalid tolerance for {key}")
    return {**allowed, **limits}


def cluster_interval(metric, y, scores, groups, unit, repeats, seed, prediction_space=None):
    """Percentile interval for a frozen predictor, resampling independent groups."""
    _, first, inverse, counts = np.unique(groups, return_index=True, return_inverse=True, return_counts=True)
    members = np.split(np.argsort(inverse, kind="stable"), np.cumsum(counts)[:-1])
    if unit == "group":
        # quality() already checked label consistency within each group.
        y = y[first]
        if metric == "auroc" and prediction_space:
            scores = probabilities(scores, prediction_space)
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


def gate(expected, actual, metric=None, max_drop=None, targets=None, groups=None, *, limits=None, prediction_space="logits",
         allow_constant_targets=False):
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
    caps = tolerances(metric, max_drop, limits or {})
    baseline = quality(metric, targets, expected, groups, prediction_space, allow_constant_targets=allow_constant_targets)
    before = additional_scores(metric, targets, expected, groups, prediction_space)
    try:
        candidate = quality(metric, targets, actual, groups, prediction_space, allow_constant_targets=allow_constant_targets)
        after = additional_scores(metric, targets, actual, groups, prediction_space)
    except UndefinedScore as exc:
        return {"passed": False, "mode": metric, "baseline": baseline, "reason": str(exc)}
    drops = [a - b if a is not None else None for a, b in zip(baseline, candidate)]
    checks = {}
    for name, cap in caps.items():
        sign = 1 if name == "average_precision" else -1
        losses = [sign * (a - b) for a, b in zip(before[name], after[name])]
        checks[name] = {"baseline": before[name], "candidate": after[name], "degradation": losses,
                        "limit": cap, "passed": all(v <= cap for v in losses)}
    return {"passed": all(drop is None or drop <= max_drop for drop in drops) and all(v["passed"] for v in checks.values()),
            "quality_checks": checks, "mode": metric, "baseline": baseline,
            "candidate": candidate, "drop": drops, "max_drop": max_drop}


def compare(expected_path, actual_path, targets_path=None, metric=None, max_drop=None, unit="sample", limits=None, prediction_space="logits"):
    if metric is None:
        if targets_path is not None or max_drop is not None or unit != "sample" or limits or prediction_space != "logits":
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
    return {**gate(expected, actual, metric, max_drop, targets, groups, limits=limits, prediction_space=prediction_space), "samples": len(ids),
            "scoring_units": len(set(groups)) if groups is not None else len(ids), "unit": unit}
