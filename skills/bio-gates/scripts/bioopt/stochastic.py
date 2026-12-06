"""Paired-seed confidence bounds for partitions, embeddings and spatial graphs."""

import hashlib
import json
import math
from pathlib import Path
from zipfile import BadZipFile

import numpy as np

FIELDS = {"ari": "labels", "nmi": "labels", "knn": "embedding", "boundary": "labels", "moran": "signal", "hotspot": "signal", "local_moran": "signal"}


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


def categories(array, order, field):
    if array.dtype.kind == "S":
        array = np.char.decode(array, "utf-8")
    if array.shape != (len(order),) or array.dtype.kind != "U" or np.any(np.char.strip(array) == ""):
        raise ValueError(f"{field} must contain one nonempty string per observation")
    return array[order]


def read_graph(path, *, with_regions=False):
    with np.load(path, allow_pickle=False) as graph:
        ids, order = ordered_ids(graph)
        if with_regions and "regions" not in graph:
            raise ValueError("region_sites requires frozen regions in the graph NPZ")
        regions = categories(graph["regions"], order, "regions") if with_regions else None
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
    graph = (ends[:, 0], ends[:, 1], weights)
    return (ids, graph, regions) if with_regions else (ids, graph)


def centered_signal(signal):
    z = signal.astype(np.float64)
    scale = np.max(np.abs(z))
    if scale:
        z /= scale
    z -= z.mean()
    den = np.dot(z, z)
    if den == 0:
        raise ValueError("Moran's I is undefined for a constant signal")
    return z, den / len(z)


def moran(signal, graph):
    left, right, w = graph
    z, variance = centered_signal(signal)
    return float(np.dot(w, z[left] * z[right]) / (w.sum() * variance))


class LocalMoran:
    """Row-standardized local Moran values at fixed sites, using their full neighbourhoods."""

    def __init__(self, ids, graph, rule, regions=None):
        left, right, weights = graph
        degree = np.bincount(left, minlength=len(ids)) + np.bincount(right, minlength=len(ids))
        eligible = np.flatnonzero(degree)
        self.region_slices = {}
        coverage = {}
        if "region_sites" in rule:
            if regions is None or len(regions) != len(ids):
                raise ValueError("frozen region labels are required for stratified sampling")
            labels, index, totals = np.unique(regions, return_inverse=True, return_counts=True)
            if set(labels) != set(rule["region_sites"]):
                raise ValueError("region_sites must name every frozen region exactly once")
            # Group sites once. read_graph already ordered the observations by ID.
            order = eligible[np.argsort(index[eligible], kind="stable")]
            counts = np.bincount(index[eligible], minlength=len(labels))
            groups = np.split(order, np.cumsum(counts)[:-1])
            chunks = []
            offset = 0
            for label, total, group in zip(labels, totals, groups):
                if not len(group):
                    raise ValueError(f"no nonisolated sites in frozen region {label}")
                cap = rule["region_sites"][label]
                if cap < len(group):
                    # A change in another region's budget cannot move these sites.
                    key = f"{rule['sample_seed']}:{label}".encode()
                    rng = np.random.default_rng(int.from_bytes(hashlib.sha256(key).digest(), "big"))
                    selected = np.sort(rng.choice(group, cap, replace=False))
                else:
                    selected = group
                chunks.append(selected)
                self.region_slices[str(label)] = slice(offset, offset + len(selected))
                offset += len(selected)
                coverage[str(label)] = {"total": int(total), "eligible_sites": len(group), "sites": len(selected),
                                       "isolates": int(total) - len(group)}
            self.sites = np.concatenate(chunks)
        else:
            self.sites = eligible
            cap = rule.get("max_sites", len(eligible))
            if cap < len(eligible):
                rng = np.random.default_rng(rule["sample_seed"])
                self.sites = np.sort(rng.choice(eligible, cap, replace=False))
        slot = np.full(len(ids), -1, dtype=np.intp)
        slot[self.sites] = np.arange(len(self.sites))
        a, b = slot[left] >= 0, slot[right] >= 0
        self.rows = np.concatenate([slot[left[a]], slot[right[b]]])
        self.neighbours = np.concatenate([right[a], left[b]])
        w = np.concatenate([weights[a], weights[b]])
        self.weights = w / np.bincount(self.rows, weights=w)[self.rows]
        digest = hashlib.sha256()
        for i in self.sites:
            name = ids[i].encode("utf-8")
            digest.update(len(name).to_bytes(4, "big") + name)
        self.coverage = {"sites": len(self.sites), "eligible_sites": len(eligible), "isolates": len(ids) - len(eligible),
                         "incident_arcs": len(w), "site_ids_sha256": digest.hexdigest(),
                         "sampled": len(self.sites) < len(eligible)}
        if coverage:
            self.coverage["regions"] = coverage

    def values(self, signal):
        z, variance = centered_signal(signal)
        lag = np.bincount(self.rows, weights=self.weights * z[self.neighbours])
        return z[self.sites] * lag / variance


def hotspot_overlap(a, b, fraction):
    """Jaccard overlap of high-signal observation IDs, including cutoff ties."""
    k = math.ceil(len(a) * fraction)
    masks = []
    for signal in (a, b):
        cutoff = np.partition(signal, len(signal) - k)[-k]
        selected = signal >= cutoff
        if selected.all():
            raise ValueError("hotspot cutoff selects every observation; no localized hotspot is defined")
        masks.append(selected)
    left, right = masks
    return float(np.count_nonzero(left & right) / np.count_nonzero(left | right))


def boundary(labels, other, graph):
    left, right, w = graph
    a, b = labels[left] != labels[right], other[left] != other[right]
    total = w[a].sum() + w[b].sum()
    return float(2 * w[a & b].sum() / total) if total else 1.0


def neighbors(tree, rows, k, *, reject_coincident=False):
    # Rows are in lexical observation-ID order. Resolve cutoff ties by that ID.
    n = tree.n
    d, idx = tree.query(tree.data[rows], k=min(k + 2, n))
    if np.any(idx >= n) or not np.isfinite(d).all():
        raise ValueError("embedding distance exceeds the finite range of the neighbor search")
    d[idx == rows[:, None]] = np.inf
    order = np.lexsort((idx, d), axis=1)
    nearest = np.take_along_axis(idx, order[:, :k], axis=1)
    cutoff = np.take_along_axis(d, order[:, k-1:k+1], axis=1)
    if reject_coincident and np.any(cutoff[:, 0] == 0):
        raise ValueError("k nearest cells coincide with the center; embedding neighborhoods are undefined")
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
        key = "max_delta" if name in {"moran", "local_moran"} else "min"
        expected = {key} | {"knn": {"k"}, "hotspot": {"fraction"}}.get(name, set())
        if name == "local_moran" and isinstance(rule, dict):
            if "region_sites" in rule:
                expected |= {"region_sites", "sample_seed"}
            elif "max_sites" in rule:
                expected |= {"max_sites", "sample_seed"}
        if not isinstance(rule, dict) or set(rule) != expected:
            raise ValueError(f"{name} requires {sorted(expected)}")
        if name == "local_moran" and "sample_seed" in rule:
            if type(rule["sample_seed"]) is not int or rule["sample_seed"] < 0:
                raise ValueError("local Moran sampling requires a nonnegative integer sample_seed")
            if "max_sites" in rule and (type(rule["max_sites"]) is not int or rule["max_sites"] < 1):
                raise ValueError("sampled local Moran requires positive max_sites")
            if "region_sites" in rule:
                quotas = rule["region_sites"]
                if (not isinstance(quotas, dict) or not quotas or
                        any(not name.strip() or type(cap) is not int or cap < 1 for name, cap in quotas.items())):
                    raise ValueError("region_sites requires a positive integer quota per named region")
        bound = rule[key]
        if type(bound) not in (int, float) or not math.isfinite(bound):
            raise ValueError(f"invalid {name} threshold")
        valid = bound >= 0 if name in {"moran", "local_moran"} else (-1 if name == "ari" else 0) <= bound <= 1
        if not valid:
            raise ValueError(f"out-of-range {name} threshold")
        if name == "knn" and (type(rule["k"]) is not int or rule["k"] < 1):
            raise ValueError("knn requires a positive integer k")
        if name == "hotspot" and (type(rule["fraction"]) not in (int, float) or not 0 < rule["fraction"] < 1):
            raise ValueError("hotspot fraction must be strictly between zero and one")
    spatial = bool(metrics.keys() & {"boundary", "moran", "local_moran"})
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


def scores(a, b, metrics, graph, local=None, *, regional=None):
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
    if "local_moran" in metrics:
        delta = np.abs(local.values(a["signal"]) - local.values(b["signal"]))
        values["local_moran"] = float(delta.max())
        if regional is not None:
            regional.update({name: float(delta[sl].max()) for name, sl in local.region_slices.items()})
    if "hotspot" in metrics:
        values["hotspot"] = hotspot_overlap(a["signal"], b["signal"], metrics["hotspot"]["fraction"])
    if not all(math.isfinite(score) for score in values.values()):
        raise ValueError("undefined metric in a paired seed")
    return values


def compare(expected, actual, config, *, cluster_ids=None):
    spec, rank = read_config(Path(config))
    metrics = spec["metrics"]
    fields = {FIELDS[name] for name in metrics}
    if cluster_ids is not None and (set(metrics) - {"ari", "nmi"} or len(set(cluster_ids)) != len(cluster_ids)
                                    or len(cluster_ids) < 2):
        raise ValueError("a clustering stratum requires distinct observation IDs and partition metrics")
    ids = graph = regions = None
    if "graph" in spec:
        path = Path(config).parent / spec["graph"]
        if "region_sites" in metrics.get("local_moran", {}):
            ids, graph, regions = read_graph(path, with_regions=True)
        else:
            ids, graph = read_graph(path)
    local = LocalMoran(ids, graph, metrics["local_moran"], regions) if "local_moran" in metrics else None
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
        if cluster_ids is not None:
            mask = np.isin(ids, cluster_ids)
            if np.count_nonzero(mask) != len(cluster_ids):
                raise ValueError("a frozen clustering stratum ID is missing")
            a, b = {"labels": a["labels"][mask]}, {"labels": b["labels"][mask]}
        regional = {}
        record = {"seed": seed, **scores(a, b, metrics, graph, local, regional=regional)}
        if regional:
            record["local_moran_by_region"] = regional
        records.append(record)
    checks = {}
    for name, rule in metrics.items():
        ordered = sorted(record[name] for record in records)
        upper = name in {"moran", "local_moran"}
        bound = ordered[-rank] if upper else ordered[rank - 1]
        passed = bound <= rule["max_delta"] if upper else bound >= rule["min"]
        checks[name] = {**rule, "median": float(np.median(ordered)), "bound": bound,
                        "side": "upper" if upper else "lower", "passed": passed}
    return {"status": "pass" if all(c["passed"] for c in checks.values()) else "different",
            **({"local_moran_coverage": local.coverage} if local is not None else {}),
            "observations": len(cluster_ids) if cluster_ids is not None else len(ids),
            "confidence": spec["confidence"], "order_statistic": rank,
            "method": "one-sided exact median bounds with Bonferroni adjustment", "metrics": checks, "runs": records}
