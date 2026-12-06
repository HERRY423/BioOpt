"""Research gate for batch mixing and cell-type preservation in a frozen embedding cohort."""

import hashlib
import json

import numpy as np
from scipy.spatial import cKDTree
from scipy.stats import hypergeom

from .common import fingerprinted
from .stochastic import categories, neighbors, ordered_ids, read_run


def read_design(path):
    raw = path.read_bytes()
    spec = json.loads(raw.decode("utf-8-sig"))
    limits = ("min_mixing_acceptance", "min_label_purity", "max_mixing_drop", "max_purity_drop")
    if not isinstance(spec, dict) or set(spec) != {"metadata", "labels", "k", "alpha", *limits}:
        raise ValueError("integration requires metadata, labels, k, alpha and four mixing/purity thresholds")
    if not isinstance(spec["metadata"], str) or not spec["metadata"].strip():
        raise ValueError("supply an independent metadata NPZ")
    labels = spec["labels"]
    if (not isinstance(labels, list) or len(labels) < 2 or not all(isinstance(x, str) and x.strip() for x in labels)
            or len(set(labels)) != len(labels)):
        raise ValueError("freeze at least two distinct biological labels")
    if type(spec["k"]) is not int or spec["k"] < 1:
        raise ValueError("k must be a positive integer")
    if type(spec["alpha"]) not in (float, int) or not 0 < spec["alpha"] < 1:
        raise ValueError("alpha must lie strictly between zero and one")
    for key in limits:
        if type(spec[key]) not in (float, int) or not 0 <= spec[key] <= 1:
            raise ValueError(f"{key} must be a fraction in [0, 1]")
    return spec, hashlib.sha256(raw).hexdigest()


def batch_count_test(counts, k, alpha):
    """Lookup conditional two-sided tests for all possible observed batch counts.

    Conditional on the focal cell, each batch count in a random k-neighbourhood
    is hypergeometric. For two batches the counts are complementary. For three
    or more, Bonferroni controls the probability of any marginal rejection.
    """
    n = int(sum(counts)) - 1
    if len(counts) < 2 or k >= n:
        raise ValueError("mixing is not estimable: each label needs multiple batches and more than k+1 cells")
    threshold = alpha / (len(counts) if len(counts) > 2 else 1)
    reject = np.zeros((len(counts), 2, k + 1), dtype=bool)
    for batch, size in enumerate(counts):
        for own in (0, 1):
            available = int(size) - own
            possible = np.arange(max(0, k - (n - available)), min(k, available) + 1)
            dist = hypergeom(n, available, k)
            p = np.minimum(1., 2 * np.minimum(dist.cdf(possible), dist.sf(possible - 1)))
            reject[batch, own, possible] = p <= threshold
    testable = reject.any(axis=2)
    # At least one attainable neighbourhood must be capable of rejection for each focal batch.
    other = testable[:, 0]
    if not np.all(testable[:, 1] | (other.sum() > other.astype(int))):
        raise ValueError("mixing is not estimable: no detectable batch imbalance for a focal batch at this k and alpha")
    return reject


def neighborhoods(points, k, batch_count=1):
    tree = cKDTree(points)
    size = max(1, min(2048, 65536 // max(k, batch_count)))
    for start in range(0, len(points), size):
        rows = np.arange(start, min(start + size, len(points)))
        yield rows, neighbors(tree, rows, k, reject_coincident=True)


def mixing(points, origins, table, k):
    accepted = np.empty(len(origins), dtype=bool)
    size = len(table)
    for rows, near in neighborhoods(points, k, size):
        offset = np.arange(len(rows))[:, None] * size
        counts = np.bincount((origins[near] + offset).ravel(), minlength=len(rows) * size).reshape(-1, size)
        own = np.arange(size) == origins[rows, None]
        accepted[rows] = ~np.any(table[np.arange(size), own.astype(int), counts], axis=1)
    return accepted


def evaluate(points, labels, strata, k):
    purity = np.empty(len(labels))
    for rows, near in neighborhoods(points, k):
        purity[rows] = np.mean(labels[near] == labels[rows, None], axis=1)
    scores = {}
    for label, (indices, batches, origins, counts, test) in strata.items():
        accepted = mixing(points[indices], origins, test, k)
        mix = np.bincount(origins, weights=accepted) / counts
        bio = np.bincount(origins, weights=purity[indices]) / counts
        scores[label] = {str(name): {"cells": int(n), "mixing_acceptance": float(a), "label_purity": float(b)}
                         for name, n, a, b in zip(batches, counts, mix, bio)}
    return scores


def compare(expected, actual, config):
    spec, config_hash = read_design(config)
    path = config.parent / spec["metadata"]
    if path.samefile(expected) or path.samefile(actual):
        raise ValueError("metadata must be independent of both embeddings")
    with fingerprinted(path) as (stream, meta_hash):
        with np.load(stream, allow_pickle=False) as meta:
            ids, order = ordered_ids(meta)
            labels = categories(meta["labels"], order, "labels")
            batches = categories(meta["batches"], order, "batches")
    if set(labels) != set(spec["labels"]):
        raise ValueError("frozen labels must exactly cover the independent cohort")
    strata = {}
    for label in spec["labels"]:
        indices = np.flatnonzero(labels == label)
        names, origins, counts = np.unique(batches[indices], return_inverse=True, return_counts=True)
        try:
            table = batch_count_test(counts, spec["k"], spec["alpha"])
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc
        strata[label] = indices, names, origins, counts, table

    def score(source):
        with fingerprinted(source) as (stream, digest):
            row_ids, data = read_run(stream, ["embedding"])
        if not np.array_equal(row_ids, ids):
            raise ValueError("embedding IDs must match the independent cohort")
        return evaluate(data["embedding"], labels, strata, spec["k"]), digest

    baseline, base_hash = score(expected)
    candidate, new_hash = score(actual)
    result = {}
    passed = True
    for label, rows in baseline.items():
        result[label] = {}
        for batch, ref in rows.items():
            new = candidate[label][batch]
            mix, purity = "mixing_acceptance", "label_purity"
            checks = {
                "mixing": min(ref[mix], new[mix]) >= spec["min_mixing_acceptance"] and
                          ref[mix] - new[mix] <= spec["max_mixing_drop"],
                "purity": min(ref[purity], new[purity]) >= spec["min_label_purity"] and
                          ref[purity] - new[purity] <= spec["max_purity_drop"],
            }
            result[label][batch] = {"reference": ref, "candidate": new, "checks": checks}
            passed = passed and all(checks.values())
    return {"status": "pass" if passed else "different", "scope": "research comparison on a fixed annotated cohort",
            "method": "conditional hypergeometric batch counts within type; global kNN label purity",
            "cells": len(ids), "strata": result, "design": spec,
            "sha256": {"config": config_hash, "metadata": meta_hash, "reference": base_hash, "candidate": new_hash}}
