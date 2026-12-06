"""Evaluate matched-control expression changes on a prespecified gene panel."""

import hashlib
import json
import math

import numpy as np

from .metrics import UndefinedScore, group_means, load_predictions, pearson


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_panel(path):
    panel = json.loads(path.read_text(encoding="utf-8-sig"))
    return validate_panel(panel)


def validate_panel(panel, require_rank=False):
    required = {"genes", "min_delta_pearson", "max_delta_rmse", "min_direction_agreement"}
    if require_rank:
        required.add("min_delta_spearman")
    if not isinstance(panel, dict) or not required <= panel.keys() or panel.keys() - required - {"min_delta_spearman"}:
        raise ValueError(f"response panel requires {sorted(required)}")
    genes = panel["genes"]
    if (not isinstance(genes, list) or len(genes) < 3 or not all(isinstance(g, str) and g.strip() for g in genes)
            or len(genes) != len(set(genes))):
        raise ValueError("prespecify at least three distinct named responsive genes")
    for key, low, high in (("min_delta_pearson", -1, 1), ("max_delta_rmse", 0, math.inf), ("min_direction_agreement", 0, 1)):
        value = panel[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"invalid {key} in panel")
    if "min_delta_spearman" in panel:
        rank = panel["min_delta_spearman"]
        if type(rank) not in (int, float) or not -1 <= rank <= 1:
            raise ValueError("min_delta_spearman must lie between -1 and 1")
    return panel


def average_ranks(values):
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    return (np.cumsum(counts) - (counts - 1) / 2)[inverse]


def delta_scores(observed, predicted, panel):
    try:
        corr = pearson(observed, predicted)
        rank_corr = pearson(average_ranks(observed), average_ranks(predicted))
    except UndefinedScore:
        corr = rank_corr = None
    diff = predicted - observed
    scale = np.max(np.abs(diff))
    rmse = float(scale * np.sqrt(np.mean((diff / scale) ** 2))) if scale else 0.0
    if not math.isfinite(rmse):
        raise ValueError("delta RMSE exceeds the reportable range")
    changed = observed != 0
    agreement = float(np.mean(np.sign(predicted[changed]) == np.sign(observed[changed])))
    return {"delta_pearson": corr, "delta_spearman": rank_corr, "delta_rmse": rmse, "direction_agreement": agreement,
            "passed": corr is not None and corr >= panel["min_delta_pearson"] and rmse <= panel["max_delta_rmse"]
            and agreement >= panel["min_direction_agreement"] and rank_corr >= panel.get("min_delta_spearman", -1)}


def validate_study(spec, identifiers, sample_id):
    rule = spec.get("response")
    fields = {"condition", "controls", "panel"}
    if "baseline_min_gain" in spec:
        fields.add("min_delta_gain")
    if not isinstance(rule, dict) or set(rule) != fields:
        raise ValueError(f"perturbation studies require response fields {sorted(fields)}")
    panel = validate_panel(rule["panel"], require_rank=True)
    targets, controls, condition = spec["target"], rule["controls"], rule["condition"]
    if not isinstance(targets, list) or not set(panel["genes"]) <= set(targets):
        raise ValueError("the response panel must be a subset of the named study targets")
    if not isinstance(condition, str) or not condition.strip() or condition in targets or condition == sample_id:
        raise ValueError("supply a separate condition column")
    if (not isinstance(controls, dict) or set(controls) != set(panel["genes"])
            or not all(isinstance(v, str) and v.strip() for v in controls.values())
            or len(set(controls.values())) != len(controls)
            or set(controls.values()) & (set(targets) | identifiers | {condition})):
        raise ValueError("map each panel gene to a distinct matched-control measurement column")
    if "min_delta_gain" in rule:
        margin = rule["min_delta_gain"]
        if type(margin) not in (float, int) or not 0 <= margin <= 2:
            raise ValueError("min_delta_gain must be a finite delta Pearson margin between zero and two")


class StudyResponse:
    """The frozen matched-control comparison for a single validation or test fold."""

    def __init__(self, rows, y, spec, simple_predictions=None, groups=None):
        rule = spec["response"]
        self.panel = rule["panel"]
        self.columns = [spec["target"].index(g) for g in self.panel["genes"]]
        conditions = [row.get(rule["condition"], "") for row in rows]
        if not all(c.strip() for c in conditions):
            raise ValueError("missing response condition in a scored fold")
        self.labels, self.inverse, self.counts = np.unique(conditions, return_inverse=True, return_counts=True)
        self.groups = None
        if groups is not None:
            # A donor contributes a single mean within each condition, even with unequal replicate counts.
            pairs, self.groups, self.group_sizes = np.unique(np.column_stack([conditions, groups]), axis=0,
                                                            return_inverse=True, return_counts=True)
            self.groups = self.groups.reshape(-1)
            self.unit_inverse = np.searchsorted(self.labels, pairs[:, 0])
            self.unit_counts = np.bincount(self.unit_inverse)
        try:
            controls = np.array([[float(row[rule["controls"][g]]) for g in self.panel["genes"]] for row in rows])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("each scored sample needs numeric matched controls for every panel gene") from exc
        if not np.isfinite(controls).all():
            raise ValueError("matched controls must be finite")
        self.controls = self.means(controls)
        self.truth = self.deltas(y)
        if any(np.all(t == t[0]) for t in self.truth):
            raise ValueError("observed panel response has no between-gene variation in a condition")
        self.margin = rule.get("min_delta_gain")
        self.baselines = {k: self.scores(v) for k, v in (simple_predictions or {}).items()}

    def means(self, values):
        if self.groups is not None:
            per_unit = group_means(values, self.groups, self.group_sizes)
            return group_means(per_unit, self.unit_inverse, self.unit_counts)
        return group_means(values, self.inverse, self.counts)

    def deltas(self, values):
        delta = self.means(values[:, self.columns]) - self.controls
        if not np.isfinite(delta).all():
            raise ValueError("nonfinite matched-control delta")
        return delta

    def scores(self, values):
        return [delta_scores(y, p, self.panel) for y, p in zip(self.truth, self.deltas(values))]

    def assess(self, values):
        results = self.scores(values)
        conditions = {}
        for i, (name, row) in enumerate(zip(self.labels, results)):
            row["samples"] = int(self.counts[i])
            if self.groups is not None:
                row["groups"] = int(self.unit_counts[i])
            if self.baselines:
                row["baseline_comparisons"] = {}
                for kind, scores in self.baselines.items():
                    baseline = scores[i]["delta_pearson"]
                    gain = row["delta_pearson"] - baseline if None not in (baseline, row["delta_pearson"]) else None
                    passed = gain is not None and gain > 0 and gain >= self.margin
                    row["baseline_comparisons"][kind] = {"delta_pearson": baseline, "gain": gain, "passed": passed}
                    row["passed"] = row["passed"] and passed
            conditions[str(name)] = row
        correlations = [row["delta_pearson"] for row in results]
        return {"conditions": conditions, "passed": all(r["passed"] for r in results), "min_delta_gain": self.margin,
                "mean_delta_pearson": float(np.mean(correlations)) if None not in correlations else None}


def compare_response(expected, actual, targets, controls, panel_path):
    inputs = {"targets": targets, "controls": controls, "panel": panel_path}
    def stamp(path):
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    stamps = {p: stamp(p) for p in (expected, actual, *inputs.values())}
    if targets.samefile(controls) or any(p.samefile(t) for p in (expected, actual) for t in (controls, targets)):
        raise ValueError("supply independent observed targets and matched controls")
    panel = read_panel(panel_path)
    ids, observed, genes, conditions = load_predictions(targets)
    if conditions is None or genes is None or observed.ndim != 2 or not set(panel["genes"]) <= set(genes):
        raise ValueError("targets need a sample-by-gene matrix with groups (conditions) and all prespecified genes")
    labels, inverse, counts = np.unique(conditions, return_inverse=True, return_counts=True)

    def condition_means(row_ids, matrix, columns):
        if matrix.ndim != 2 or columns is None or set(row_ids) != set(ids) or set(columns) != set(genes):
            raise ValueError("samples and named gene axes must match the independent targets")
        rows = {name: i for i, name in enumerate(row_ids)}
        cols = {name: i for i, name in enumerate(columns)}
        selected = matrix[np.ix_([rows[name] for name in ids], [cols[name] for name in panel["genes"]])]
        return group_means(selected, inverse, counts)

    def means_from(path):
        row_ids, matrix, columns, _ = load_predictions(path)
        return condition_means(row_ids, matrix, columns)

    base = means_from(controls)
    truth = condition_means(ids, observed, genes) - base
    del observed
    predictions = {side: means_from(p) - base for side, p in (("baseline", expected), ("candidate", actual))}
    if not np.isfinite(truth).all() or any(not np.isfinite(v).all() for v in predictions.values()):
        raise ValueError("nonfinite control-subtracted expression")
    by_condition = {}
    for i, label in enumerate(labels):
        if np.all(truth[i] == truth[i, 0]):
            raise ValueError(f"observed panel response has no between-gene variation in condition {label}")
        by_condition[str(label)] = {"samples": int(counts[i]), **{
            side: delta_scores(truth[i], values[i], panel) for side, values in predictions.items()}}
    passed = all(row[side]["passed"] for row in by_condition.values() for side in predictions)
    hashes = {name: file_hash(p) for name, p in inputs.items()}
    if any(stamp(p) != value for p, value in stamps.items()):
        raise ValueError("an input changed while scoring the response")
    return {"status": "pass" if passed else "different", "conditions": by_condition, "panel": panel,
            "sha256": hashes}
