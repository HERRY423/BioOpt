"""Paired-seed confidence bounds for partitions, embeddings and spatial graphs."""

import json
import math
from pathlib import Path
from zipfile import BadZipFile

import numpy as np

FIELDS = {"ari": "labels", "nmi": "labels", "knn": "embedding", "boundary": "labels", "moran": "signal"}


def ordered_ids(archive):
    ids = archive["ids"]
    if ids.dtype.kind == "S":
        ids = np.char.decode(ids, "utf-8")
    if ids.ndim != 1 or ids.dtype.kind != "U" or len(ids) < 2 or np.any(np.char.strip(ids) == ""):
        raise ValueError("ids must contain at least two nonempty string identifiers")
    order = np.argsort(ids, kind="stable")
    ids = ids[order]
    if np.any(ids[1:] == ids[:-1]):
        raise ValueError("duplicate observation IDs")
    return ids, order


def read_run(path, fields):
    with np.load(path, allow_pickle=False) as archive:
        ids, order = ordered_ids(archive)
        result = {}
        for field in fields:
            array = archive[field]
            if array.ndim != (2 if field == "embedding" else 1) or len(array) != len(ids):
                raise ValueError(f"{path}: invalid {field} shape")
            if field == "labels":
                if array.dtype.kind not in "iubUS":
                    raise ValueError("labels must be integer or string categories")
            elif (array.dtype.kind not in "uif" or not array.size or not np.isfinite(array).all()):
                raise ValueError(f"{path}: {field} must contain finite numbers")
            result[field] = array[order]
    return ids, result


def read_graph(path):
    with np.load(path, allow_pickle=False) as graph:
        ids, order = ordered_ids(graph)
        edges = graph["edges"]
        if (edges.ndim != 2 or edges.shape[1] != 2 or not len(edges) or edges.dtype.kind not in "iu"
                or edges.min() < 0 or edges.max() >= len(ids)):
            raise ValueError("graph edges must be pairs of valid row indices into its own ids")
        ends = np.sort(np.argsort(order)[edges], axis=1)
        if np.any(ends[:, 0] == ends[:, 1]) or len(np.unique(ends, axis=0)) != len(ends):
            raise ValueError("the undirected graph contains self-loops or duplicate edges")
        weights = graph["weights"] if "weights" in graph else np.ones(len(ends))
        if (weights.shape != (len(ends),) or weights.dtype.kind not in "iuf" or not np.isfinite(weights).all()
                or np.any(weights <= 0)):
            raise ValueError("graph weights must be positive finite numbers, one per edge")
    weights = weights.astype(np.float64)
    weights /= weights.max()
    return ids, (ends[:, 0], ends[:, 1], weights)


def moran(signal, graph):
    left, right, w = graph
    z = signal.astype(np.float64)
    scale = np.max(np.abs(z))
    if scale:
        z /= scale
    z -= z.mean()
    den = np.dot(z, z)
    if den == 0:
        raise ValueError("Moran's I is undefined for a constant signal")
    return float(len(z) * np.dot(w, z[left] * z[right]) / (w.sum() * den))


def boundary(labels, other, graph):
    left, right, w = graph
    a, b = labels[left] != labels[right], other[left] != other[right]
    total = w[a].sum() + w[b].sum()
    return float(2 * w[a & b].sum() / total) if total else 1.0


def neighbors(tree, rows, k):
    # Rows are in lexical observation-ID order. Resolve cutoff ties by that ID.
    n = tree.n
    d, idx = tree.query(tree.data[rows], k=min(k + 2, n))
    if np.any(idx >= n) or not np.isfinite(d).all():
        raise ValueError("embedding distance exceeds the finite range of the neighbor search")
    d[idx == rows[:, None]] = np.inf
    order = np.lexsort((idx, d), axis=1)
    nearest = np.take_along_axis(idx, order[:, :k], axis=1)
    cutoff = np.take_along_axis(d, order[:, k-1:k+1], axis=1)
    for pos in np.flatnonzero(cutoff[:, 0] == cutoff[:, 1]):
        row = rows[pos]
        tied = np.asarray(tree.query_ball_point(tree.data[row], np.nextafter(cutoff[pos, 0], np.inf)))
        tied = tied[tied != row]
        delta = tree.data[tied] - tree.data[row]
        nearest[pos] = tied[np.lexsort((tied, np.einsum("ij,ij->i", delta, delta)))[:k]]
    return nearest


def knn_overlap(a, b, k):
    from scipy.spatial import cKDTree
    n = len(a)
    if k >= n:
        raise ValueError("k must be smaller than the observation count")
    trees = [cKDTree(points) for points in (a, b)]
    hits = 0
    batch = max(1, min(2048, 65536 // k))
    for start in range(0, n, batch):
        rows = np.arange(start, min(start + batch, n))
        offsets = n * np.arange(len(rows), dtype=np.int64)[:, None]
        left, right = [neighbors(tree, rows, k) + offsets for tree in trees]
        hits += np.isin(left.ravel(), right.ravel(), assume_unique=True).sum()
    return float(hits / (n * k))


def read_config(path):
    spec = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(spec, dict) or set(spec) - {"seeds", "metrics", "confidence", "graph"}:
        raise ValueError("invalid stochastic configuration keys")
    seeds, metrics = spec.get("seeds"), spec.get("metrics")
    if (not isinstance(seeds, list) or not seeds or any(type(s) is not int for s in seeds)
            or len(seeds) != len(set(seeds))):
        raise ValueError("supply distinct integer seeds")
    if not isinstance(metrics, dict) or not metrics or set(metrics) - FIELDS.keys():
        raise ValueError(f"choose at least one of {', '.join(FIELDS)}")
    for name, rule in metrics.items():
        key = "max_delta" if name == "moran" else "min"
        expected = {key, "k"} if name == "knn" else {key}
        if not isinstance(rule, dict) or set(rule) != expected:
            raise ValueError(f"{name} requires {sorted(expected)}")
        bound = rule[key]
        if type(bound) not in (int, float) or not math.isfinite(bound):
            raise ValueError(f"invalid {name} threshold")
        valid = bound >= 0 if name == "moran" else (-1 if name == "ari" else 0) <= bound <= 1
        if not valid:
            raise ValueError(f"out-of-range {name} threshold")
        if name == "knn" and (type(rule["k"]) is not int or rule["k"] < 1):
            raise ValueError("knn requires a positive integer k")
    spatial = bool(metrics.keys() & {"boundary", "moran"})
    if spatial != ("graph" in spec) or spatial and not isinstance(spec["graph"], str):
        raise ValueError("spatial metrics require a frozen graph NPZ")
    confidence = spec.setdefault("confidence", 0.95)
    if type(confidence) not in (int, float) or not 0.5 < confidence < 1:
        raise ValueError("confidence must be between 0.5 and 1")
    # Invert a one-sided sign test for the population median. Bonferroni
    # covers all requested inequalities without assuming independent metrics.
    n = len(seeds)
    tail = 0
    rank = 0
    for j in range(n // 2 + 1):
        tail += math.comb(n, j)
        if tail / (1 << n) > (1 - confidence) / len(metrics):
            break
        rank = j + 1
    if not rank:
        raise ValueError("too few independent seeds for the requested joint confidence and metric count")
    return spec, rank


def scores(a, b, metrics, graph):
    values = {}
    if "ari" in metrics or "nmi" in metrics:
        from sklearn.metrics import adjusted_rand_score, normalized_mutual_info_score
        if "ari" in metrics:
            values["ari"] = float(adjusted_rand_score(a["labels"], b["labels"]))
        if "nmi" in metrics:
            values["nmi"] = float(normalized_mutual_info_score(a["labels"], b["labels"], average_method="arithmetic"))
    if "knn" in metrics:
        values["knn"] = knn_overlap(a["embedding"], b["embedding"], metrics["knn"]["k"])
    if "boundary" in metrics:
        values["boundary"] = boundary(a["labels"], b["labels"], graph)
    if "moran" in metrics:
        values["moran"] = abs(moran(a["signal"], graph) - moran(b["signal"], graph))
    if not all(math.isfinite(score) for score in values.values()):
        raise ValueError("undefined metric in a paired seed")
    return values


def compare(expected, actual, config):
    spec, rank = read_config(Path(config))
    metrics = spec["metrics"]
    fields = {FIELDS[name] for name in metrics}
    ids, graph = read_graph(Path(config).parent / spec["graph"]) if "graph" in spec else (None, None)
    records = []
    for seed in spec["seeds"]:
        filename = f"seed-{seed}.npz"
        try:
            a_ids, a = read_run(expected / filename, fields)
            b_ids, b = read_run(actual / filename, fields)
        except (KeyError, BadZipFile, EOFError) as exc:
            raise ValueError(f"invalid paired archive for seed {seed}: {exc}") from exc
        if ids is None:
            ids = a_ids
        if not np.array_equal(ids, a_ids) or not np.array_equal(ids, b_ids):
            raise ValueError(f"observation IDs differ between runs, seeds or graph at seed {seed}")
        records.append({"seed": seed, **scores(a, b, metrics, graph)})
    checks = {}
    for name, rule in metrics.items():
        ordered = sorted(record[name] for record in records)
        upper = name == "moran"
        bound = ordered[-rank] if upper else ordered[rank - 1]
        passed = bound <= rule["max_delta"] if upper else bound >= rule["min"]
        checks[name] = {**rule, "median": float(np.median(ordered)), "bound": bound,
                        "side": "upper" if upper else "lower", "passed": passed}
    return {"status": "pass" if all(c["passed"] for c in checks.values()) else "different",
            "observations": len(ids), "confidence": spec["confidence"], "order_statistic": rank,
            "method": "one-sided exact median bounds with Bonferroni adjustment", "metrics": checks, "runs": records}
