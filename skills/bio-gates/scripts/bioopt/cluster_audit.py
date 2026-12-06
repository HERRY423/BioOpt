"""Compare global partition scores, recovery of named cell types and silhouette on fixed geometry."""

import hashlib
import json

import numpy as np
from sklearn.metrics import adjusted_rand_score, normalized_mutual_info_score

from .common import fingerprinted
from .stochastic import categories, ordered_ids, read_run


def agreement(a, b):
    return {"ari": float(adjusted_rand_score(a, b)),
            "nmi": float(normalized_mutual_info_score(a, b, average_method="arithmetic"))}


def label_match(indices, clusters, codes, counts):
    overlap = np.bincount(codes[indices], minlength=len(clusters))
    best = int(np.argmax(2 * overlap / (len(indices) + counts)))
    tp = int(overlap[best])
    cluster = clusters[best].item()
    if isinstance(cluster, bytes):
        cluster = cluster.decode("utf-8")
    return {"cluster": cluster, "tp": tp, "fp": int(counts[best]) - tp, "fn": len(indices) - tp,
            "precision": tp / int(counts[best]), "recall": tp / len(indices),
            "f1": 2 * tp / (len(indices) + int(counts[best]))}


def silhouette(points, partitions, strata, cap, seed):
    from scipy.spatial.distance import cdist
    # IDs are in canonical order. Freeze one sample for both partitions in each biological label.
    anchors = []
    for name, indices in strata.items():
        key = hashlib.sha256(f"{seed}:{name}".encode()).digest()
        rng = np.random.default_rng(int.from_bytes(key, "big"))
        anchors.append(indices if len(indices) <= cap else np.sort(rng.choice(indices, cap, replace=False)))
    sites = np.concatenate(anchors)
    groups = {}
    report = {}
    for side, (_, codes, counts) in partitions.items():
        if not 1 < len(counts) < len(points):
            report[side] = {"defined": False, "reason": "silhouette requires between 2 and n-1 clusters"}
            continue
        groups[side] = (codes, counts, np.argsort(codes, kind="stable"), np.r_[0, np.cumsum(counts)[:-1]],
                        np.empty(len(sites)))
    step = max(1, min(128, 524288 // len(points)))
    if not groups:
        return report
    for first in range(0, len(sites), step):
        rows = sites[first:first + step]
        distances = cdist(points[rows], points)
        if not np.isfinite(distances).all():
            raise ValueError("nonfinite distances in frozen silhouette geometry")
        for codes, counts, order, starts, values in groups.values():
            within = codes[rows]
            row = np.arange(len(rows))
            sums = np.add.reduceat(distances[:, order], starts, axis=1)
            if not np.isfinite(sums).all():
                raise ValueError("nonfinite cluster distance sums in frozen silhouette geometry")
            a = sums[row, within] / np.maximum(1, counts[within] - 1)
            means = sums / counts
            means[row, within] = np.inf
            b = np.min(means, axis=1)
            scale = np.maximum(a, b)
            scores = np.divide(b - a, scale, out=np.zeros_like(a), where=scale > 0)
            scores[counts[within] == 1] = 0.
            values[first:first + len(rows)] = scores
    for side, (_, _, _, _, values) in groups.items():
        summaries = {}
        offset = 0
        for (name, indices), selected in zip(strata.items(), anchors):
            summaries[name] = {"anchors": len(selected), "cells": len(indices),
                               "mean": float(values[offset:offset + len(selected)].mean())}
            offset += len(selected)
        estimate = sum(v["mean"] * v["cells"] for v in summaries.values()) / len(points)
        report[side] = {"defined": True, "weighted_mean": estimate, "by_label": summaries}
    return report


def compare(reference, candidate, config):
    raw = config.read_bytes()
    spec = json.loads(raw.decode("utf-8-sig"))
    if (not isinstance(spec, dict) or not {"metadata", "labels"} <= spec.keys()
            or spec.keys() - {"metadata", "labels", "silhouette"} or not isinstance(spec["metadata"], str)):
        raise ValueError("cluster audit requires independent metadata and named biological labels")
    selected = spec["labels"]
    if (not isinstance(selected, list) or not selected or not all(isinstance(s, str) and s.strip() for s in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("supply distinct nonempty labels of interest")
    sampling = spec.get("silhouette")
    if "silhouette" in spec and (not isinstance(sampling, dict) or set(sampling) != {"max_sites_per_label", "seed"}
            or type(sampling["max_sites_per_label"]) is not int or sampling["max_sites_per_label"] < 1
            or type(sampling["seed"]) is not int or sampling["seed"] < 0):
        raise ValueError("silhouette requires a positive max_sites_per_label and nonnegative seed")
    path = config.parent / spec["metadata"]
    if any(path.samefile(p) for p in (reference, candidate)):
        raise ValueError("annotation and geometry must be independent of both partitions")
    with fingerprinted(path) as (stream, meta_hash), np.load(stream, allow_pickle=False) as data:
        ids, order = ordered_ids(data)
        labels = categories(data["labels"], order, "labels")
        batches = categories(data["batches"], order, "batches") if "batches" in data else None
        if sampling:
            x = data["embedding"]
            if x.ndim != 2 or len(x) != len(ids) or not x.shape[1] or x.dtype.kind not in "fiu" or not np.isfinite(x).all():
                raise ValueError("supply finite cell-by-dimension coordinates in the frozen metadata")
            points = x[order]
            del x
    unique, inverse, counts = np.unique(labels, return_inverse=True, return_counts=True)
    if len(unique) < 2 or not set(selected) <= set(unique):
        raise ValueError("metadata must contain multiple cell types and every requested label")
    strata = dict(zip(unique.tolist(), np.split(np.argsort(inverse, kind="stable"), np.cumsum(counts)[:-1])))
    evidence = {label: {"cells": len(strata[label])} for label in selected}
    if batches is not None:
        for label, row in evidence.items():
            batch_names, n = np.unique(batches[strata[label]], return_counts=True)
            row["batch_support"] = dict(zip(batch_names.tolist(), n.tolist()))
    hashes = {"metadata": meta_hash, "config": hashlib.sha256(raw).hexdigest()}
    partitions, by_truth = {}, {}
    for side, source in (("reference", reference), ("candidate", candidate)):
        with fingerprinted(source) as (stream, input_hash):
            row_ids, data = read_run(stream, ["labels"])
        hashes[side] = input_hash
        if not np.array_equal(row_ids, ids):
            raise ValueError("partition IDs differ from the independent annotations")
        parts = np.unique(data["labels"], return_inverse=True, return_counts=True)
        partitions[side] = parts
        by_truth[side] = agreement(labels, parts[1])
        for label in selected:
            evidence[label][side] = label_match(strata[label], *parts)
    result = {"status": "evaluated", "scope": "descriptive fixed-cohort cluster audit", "cells": len(ids),
              "partition_agreement": agreement(partitions["reference"][1], partitions["candidate"][1]),
              "against_annotations": by_truth, "labels": evidence, "sha256": hashes}
    if sampling:
        result["silhouette"] = silhouette(points, partitions, strata, sampling["max_sites_per_label"], sampling["seed"])
    return result
