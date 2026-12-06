"""Replicate a rare-label clustering challenge independently in two human pancreas studies."""

import argparse
import json
from importlib.metadata import version
from pathlib import Path

import h5py
import numpy as np
from sklearn.cluster import KMeans
from sklearn.decomposition import PCA
from threadpoolctl import threadpool_limits

from bioopt import cluster_audit, fixtures
from bioopt_model.data import new_directory


def geometry(matrix):
    genes, cells = matrix.shape
    totals = np.zeros(cells)
    blocks = range(0, genes, 256)
    for start in blocks:
        block = matrix[start:start + 256, :]
        if not np.isfinite(block).all() or np.any(block < 0):
            raise ValueError("the frozen expression matrix must contain finite nonnegative counts")
        totals += block.sum(axis=0, dtype=np.float64)
    if np.any(totals <= 0):
        raise ValueError("zero-library cell in the frozen input")
    scale = 1e4 / totals
    variances = np.empty(genes)
    for start in blocks:
        block = np.log1p(matrix[start:start + 256, :] * scale)
        variances[start:start + len(block)] = block.var(axis=1)
    chosen = np.sort(np.argsort(-variances, kind="stable")[:512])
    # Read in contiguous blocks, including only selected rows in the final dense matrix.
    chunks = []
    for start in blocks:
        subset = chosen[(chosen >= start) & (chosen < start + 256)]
        if subset.size:
            chunks.append(matrix[start:start + 256, :][subset - start])
    logged = np.log1p(np.concatenate(chunks).T * scale[:, None])
    return PCA(n_components=12, svd_solver="randomized", random_state=1729).fit_transform(logged)


def run(study, source, folder):
    with h5py.File(source) as data:
        vocabulary = np.char.decode(data.attrs["CellTypes"], "utf-8")
        codes = data["col_attrs/ClusterID"][:].reshape(-1)
        labels = vocabulary[codes]
        with threadpool_limits(limits=1):
            pcs = geometry(data["matrix"])
            estimated = KMeans(n_clusters=12, n_init=5, random_state=1729).fit_predict(pcs)
    # These Loom exports omit barcodes. The immutable column index is the local cell identifier.
    ids = np.array([f"{study}-{i:05}" for i in range(len(labels))])
    np.savez(folder/"metadata.npz", ids=ids, labels=labels, embedding=pcs)
    config = folder/"audit.json"
    rule = {"metadata": "metadata.npz", "labels": ["epsilon", "gamma"],
            "silhouette": {"max_sites_per_label": 32, "seed": 73}}
    config.write_text(json.dumps(rule, indent=2) + "\n", encoding="utf-8")
    ref = folder/"reference.npz"
    np.savez(ref, ids=ids, labels=codes)
    merged = np.where(labels == "epsilon", "gamma", labels)
    results = {}
    for name, partition in (("renamed", codes + 100), ("epsilon_merged", merged), ("kmeans", estimated)):
        path = folder/(name + ".npz")
        np.savez(path, ids=ids[::-1], labels=partition[::-1])
        results[name] = cluster_audit.compare(ref, path, config)
    good, bad = results["renamed"], results["epsilon_merged"]
    if good["partition_agreement"]["ari"] != 1 or good["labels"]["epsilon"]["candidate"]["f1"] != 1:
        raise ValueError("equivalent partition failed the identity control")
    if min(bad["partition_agreement"].values()) < .95 or bad["labels"]["epsilon"]["candidate"]["f1"] >= .8:
        raise ValueError("rare-merge challenge failed to separate the frozen research criteria")
    (folder/"results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return {"cells": len(ids), "epsilon_cells": int(np.sum(labels == "epsilon")),
            "partition_agreement": {k: v["partition_agreement"] for k, v in results.items()},
            "merged_epsilon_f1": bad["labels"]["epsilon"]["candidate"]["f1"],
            "reference_silhouette": good["silhouette"]["reference"]["weighted_mean"],
            "merged_silhouette": bad["silhouette"]["candidate"]["weighted_mean"]}


def replicate(cache, dest):
    with new_directory(dest) as folder:
        report = {"versions": {name: version(name) for name in ("h5py", "scikit-learn", "numpy", "scipy")}, "studies": {}}
        for study in ("baron", "muraro"):
            entry = fixtures.fetch("pancreas-" + study, cache)
            sub = folder/study
            sub.mkdir()
            report["studies"][study] = {**run(study, Path(entry["path"]), sub), "source_sha256": entry["sha256"]}
        (folder/"summary.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(replicate(args.cache, args.out), indent=2))
