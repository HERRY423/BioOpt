"""Evaluate matched-control expression changes on a prespecified gene panel."""

from functools import lru_cache
import hashlib
import json
import math

import numpy as np

from .metrics import ConditionDonorMeans, UndefinedScore, group_means, load_predictions, pearson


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
    if not isinstance(panel, dict) or not required <= panel.keys() or panel.keys() - required - {"min_delta_spearman", "required_conditions", "donor_gate"}:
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
    if "required_conditions" in panel:
        conditions = panel["required_conditions"]
        if (not isinstance(conditions, list) or not conditions
                or not all(isinstance(c, str) and c.strip() for c in conditions)
                or len(set(conditions)) != len(conditions)):
            raise ValueError("required_conditions must list distinct named conditions")
    if "donor_gate" in panel:
        rule = panel["donor_gate"]
        if (not isinstance(rule, dict) or not {"min_donors", "min_passing_fraction"} <= rule.keys()
                or rule.keys() - {"min_donors", "min_passing_fraction", "confidence"}):
            raise ValueError("donor_gate requires min_donors and min_passing_fraction")
        if type(rule["min_donors"]) is not int or rule["min_donors"] < 2:
            raise ValueError("min_donors must be at least two distinct donors per condition")
        fraction = rule["min_passing_fraction"]
        if type(fraction) not in (int, float) or not 0 < fraction <= 1:
            raise ValueError("min_passing_fraction must lie in (0, 1]")
        if "confidence" in rule:
            conf = rule["confidence"]
            if type(conf) not in (int, float) or not .5 < conf < 1:
                raise ValueError("donor confidence must lie strictly between 0.5 and 1")
            if fraction == 1 or "required_conditions" not in panel:
                raise ValueError("a donor confidence bound requires frozen required_conditions and a target below 1")
    return panel


@lru_cache(maxsize=2048)
def donor_lower_bound(passing, total, alpha):
    """One-sided exact Clopper-Pearson lower bound for independent Bernoulli donors."""
    if passing == 0:
        return 0.
    if passing == total:
        return alpha ** (1 / total)
    from scipy.special import betaincinv
    return float(betaincinv(passing, total - passing + 1, alpha))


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
    agreement = float(np.mean(np.sign(predicted[changed]) == np.sign(observed[changed]))) if changed.any() else None
    return {"delta_pearson": corr, "delta_spearman": rank_corr, "delta_rmse": rmse, "direction_agreement": agreement,
            "passed": corr is not None and corr >= panel["min_delta_pearson"] and rmse <= panel["max_delta_rmse"]
            and agreement is not None and agreement >= panel["min_direction_agreement"] and rank_corr >= panel.get("min_delta_spearman", -1)}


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


class ResponseEvaluation:
    """Score aligned panel columns against the same controls, conditions and donor identities."""

    def __init__(self, conditions, observed, controls, panel, donors=None, *, equal_donors=False, require_attainable=False):
        self.panel = panel
        self.labels, self.inverse, self.counts = np.unique(conditions, return_inverse=True, return_counts=True)
        missing = set(panel.get("required_conditions", [])) - set(self.labels)
        if missing:
            raise ValueError(f"missing required response conditions: {sorted(missing)}")
        self.equal_donors = equal_donors
        self.donor_rule = panel.get("donor_gate")
        if self.donor_rule and "confidence" in self.donor_rule and set(self.labels) != set(panel["required_conditions"]):
            raise ValueError("donor confidence requires exactly the frozen set of required conditions")
        if equal_donors or self.donor_rule:
            if donors is None:
                raise ValueError("supply donor identities from the independent targets or study group column")
            self.pairs = ConditionDonorMeans(conditions, donors)
            self.pair_condition = np.searchsorted(self.labels, self.pairs.conditions)
            self.donor_counts = np.bincount(self.pair_condition, minlength=len(self.labels))
            if self.donor_rule and np.any(self.donor_counts < self.donor_rule["min_donors"]):
                short = self.labels[self.donor_counts < self.donor_rule["min_donors"]]
                raise ValueError(f"too few distinct donors in conditions: {short.tolist()}")
            if self.donor_rule and "confidence" in self.donor_rule:
                self.donor_family = 2 * len(self.labels)
                self.donor_alpha = (1 - self.donor_rule["confidence"]) / self.donor_family
                if require_attainable:
                    for condition, n in zip(self.labels, self.donor_counts):
                        best = donor_lower_bound(int(n), int(n), self.donor_alpha)
                        if best < self.donor_rule["min_passing_fraction"]:
                            raise ValueError(f"{condition}: even {n}/{n} donors yield a lower bound of only {best:.4g}")
        self.controls = self.means(controls)
        self.truth = self.deltas(observed)
        if any(np.all(t == t[0]) for t in self.truth[:len(self.labels)]):
            raise ValueError("observed panel response has no between-gene variation in a condition")

    def means(self, values):
        if self.equal_donors or self.donor_rule:
            per_donor = self.pairs.means(values)
        if self.equal_donors:
            pooled = group_means(per_donor, self.pair_condition, self.donor_counts)
        else:
            pooled = group_means(values, self.inverse, self.counts)
        return np.vstack([pooled, per_donor]) if self.donor_rule else pooled

    def deltas(self, values):
        delta = self.means(values) - self.controls
        if not np.isfinite(delta).all():
            raise ValueError("nonfinite matched-control delta")
        return delta

    def scores(self, values):
        return [delta_scores(y, p, self.panel) for y, p in zip(self.truth, self.deltas(values))]

    def assess(self, values, baselines=None, margin=None):
        results = self.scores(values)
        for i, row in enumerate(results):
            if baselines:
                row["baseline_comparisons"] = {}
                for kind, scores in baselines.items():
                    base, corr = scores[i]["delta_pearson"], row["delta_pearson"]
                    gain = corr - base if None not in (base, corr) else None
                    passed = gain is not None and gain > 0 and gain >= margin
                    row["baseline_comparisons"][kind] = {"delta_pearson": base, "gain": gain, "passed": passed}
                    row["passed"] = row["passed"] and passed
        conditions = {}
        for i, name in enumerate(self.labels):
            row = results[i]
            row["samples"] = int(self.counts[i])
            if self.equal_donors:
                row["groups"] = int(self.donor_counts[i])
            if self.donor_rule:
                start, end = np.searchsorted(self.pair_condition, [i, i + 1])
                donors = {str(self.pairs.donors[j]): {**results[len(self.labels) + j], "samples": int(self.pairs.counts[j])}
                          for j in range(start, end)}
                passed_count = sum(r["passed"] for r in donors.values())
                fraction = passed_count / len(donors)
                row["donor_gate"] = {**self.donor_rule, "donors": donors, "count": len(donors),
                                     "passing": passed_count, "passing_fraction": fraction,
                                     "passed": fraction >= self.donor_rule["min_passing_fraction"]}
                if "confidence" in self.donor_rule:
                    # Reserve simultaneous bounds for the two fixed predictors on every condition.
                    alpha = self.donor_alpha
                    lower = donor_lower_bound(passed_count, len(donors), alpha)
                    maximum = donor_lower_bound(len(donors), len(donors), alpha)
                    target = self.donor_rule["min_passing_fraction"]
                    row["donor_gate"].update(lower_bound=lower, per_bound_alpha=alpha, family_size=self.donor_family,
                                             method="one-sided exact Clopper-Pearson with Bonferroni",
                                             attainable_lower_bound=maximum, sufficient_design=maximum >= target,
                                             passed=lower >= target)
                row["pooled_passed"] = row["passed"]
                row["passed"] = row["passed"] and row["donor_gate"]["passed"]
            conditions[str(name)] = row
        correlations = [r["delta_pearson"] for r in conditions.values()]
        return {"conditions": conditions, "passed": all(r["passed"] for r in conditions.values()),
                "min_delta_gain": margin,
                "mean_delta_pearson": float(np.mean(correlations)) if None not in correlations else None}


class StudyResponse:
    """The frozen matched-control comparison for a single validation or test fold."""

    def __init__(self, rows, y, spec, simple_predictions=None, groups=None, *, equal_donors=None, require_attainable=False):
        rule = spec["response"]
        panel = rule["panel"]
        self.columns = [spec["target"].index(g) for g in panel["genes"]]
        conditions = [row.get(rule["condition"], "") for row in rows]
        if not all(isinstance(c, str) and c.strip() for c in conditions):
            raise ValueError("missing response condition in a scored fold")
        try:
            controls = np.array([[float(row[rule["controls"][g]]) for g in panel["genes"]] for row in rows])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("each scored sample needs numeric matched controls for every panel gene") from exc
        if not np.isfinite(controls).all():
            raise ValueError("matched controls must be finite")
        if equal_donors is None:
            equal_donors = groups is not None
        self.evaluation = ResponseEvaluation(conditions, y[:, self.columns], controls, panel, groups, equal_donors=equal_donors,
                                             require_attainable=require_attainable)
        self.margin = rule.get("min_delta_gain")
        self.baselines = {k: self.evaluation.scores(v[:, self.columns]) for k, v in (simple_predictions or {}).items()}

    def assess(self, values):
        return self.evaluation.assess(values[:, self.columns], self.baselines, self.margin)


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
    def aligned(row_ids, matrix, columns):
        if matrix.ndim != 2 or columns is None or set(row_ids) != set(ids) or set(columns) != set(genes):
            raise ValueError("samples and named gene axes must match the independent targets")
        rows = {name: i for i, name in enumerate(row_ids)}
        cols = {name: i for i, name in enumerate(columns)}
        return matrix[np.ix_([rows[name] for name in ids], [cols[name] for name in panel["genes"]])]

    def from_file(path):
        row_ids, matrix, columns, _ = load_predictions(path)
        return aligned(row_ids, matrix, columns)

    donors = None
    if "donor_gate" in panel:
        with np.load(targets, allow_pickle=False) as archive:
            if "donors" not in archive:
                raise ValueError("targets must name donors for the prespecified donor gate")
            donors = archive["donors"]
    evaluation = ResponseEvaluation(conditions, aligned(ids, observed, genes), from_file(controls), panel, donors)
    del observed
    by_condition = {}
    passed = True
    for side, path in (("baseline", expected), ("candidate", actual)):
        result = evaluation.assess(from_file(path))
        passed = passed and result["passed"]
        for name, row in result["conditions"].items():
            count = row.pop("samples")
            by_condition.setdefault(name, {"samples": count})[side] = row
    hashes = {name: file_hash(p) for name, p in inputs.items()}
    if any(stamp(p) != value for p, value in stamps.items()):
        raise ValueError("an input changed while scoring the response")
    return {"status": "pass" if passed else "different", "conditions": by_condition, "panel": panel,
            "sha256": hashes}
