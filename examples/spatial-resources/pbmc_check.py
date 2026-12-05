"""Check paired CSR/CSC analyses of the checksum-pinned PBMC3k raw matrix."""

import argparse
import json
from pathlib import Path

import anndata
import numpy as np
from sklearn.cluster import KMeans
from sklearn.decomposition import TruncatedSVD
from threadpoolctl import threadpool_limits

from bioopt import fixtures, stochastic


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("h5ad", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    verified = fixtures.verified("pbmc3k-raw", args.h5ad)
    data = anndata.read_h5ad(args.h5ad)
    matrix = data.X.tocsr().astype(np.float64)
    library = np.asarray(matrix.sum(axis=1)).ravel()
    matrix = matrix.multiply((1e4 / np.maximum(library, 1))[:, None]).tocsr()
    matrix.data = np.log1p(matrix.data)
    # Stable top-512 selection shared by both implementations.
    prevalence = np.asarray((matrix > 0).sum(axis=0)).ravel()
    columns = np.argsort(-prevalence, kind="stable")[:512]
    matrix = matrix[:, columns].tocsr()
    ids = np.asarray(data.obs_names, dtype=str)
    root = args.out
    root.mkdir(parents=True, exist_ok=False)
    seeds = [11, 23, 37, 41, 53, 67, 79, 83]
    config = root/"config.json"
    config.write_text(json.dumps({"seeds": seeds, "confidence": 0.95,
                                 "metrics": {"ari": {"min": 0.9}, "nmi": {"min": 0.9},
                                             "knn": {"min": 0.85, "k": 15}}}, indent=2))
    with threadpool_limits(1):
        for name, values in (("csr", matrix), ("csc", matrix.tocsc())):
            output = root/name
            output.mkdir()
            for seed in seeds:
                xy = TruncatedSVD(n_components=8, n_iter=5, random_state=seed).fit_transform(values)
                labels = KMeans(n_clusters=6, n_init=1, random_state=seed).fit_predict(xy)
                np.savez(output/f"seed-{seed}.npz", ids=ids, embedding=xy, labels=labels)
    result = stochastic.compare(root/"csr", root/"csc", config)
    result.update({"fixture": verified, "genes": len(columns), "components": 8, "clusters": 6})
    (root/"result.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result["metrics"]))
    return int(result["status"] != "pass")


if __name__ == "__main__":
    raise SystemExit(main())
