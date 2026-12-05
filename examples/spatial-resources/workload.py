"""Cluster synthetic spatial measurements after per-spot aggregation."""

import argparse
from pathlib import Path

import numpy as np
from sklearn.cluster import KMeans
from threadpoolctl import threadpool_limits

from aggregate import aggregate


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("table", type=Path)
    parser.add_argument("--seed", type=int, nargs="+", required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    signal = aggregate(args.table)
    positions = np.arange(len(signal))
    embedding = np.column_stack([positions % 32, positions // 32, signal / 8])
    ids = np.array([f"spot-{i:04d}" for i in positions])
    if args.out:
        args.out.mkdir(exist_ok=True)
    with threadpool_limits(1):
        for seed in args.seed:
            labels = KMeans(n_clusters=5, n_init=1, random_state=seed).fit_predict(embedding)
            if args.out:
                np.savez(args.out / f"seed-{seed}.npz", ids=ids, labels=labels, embedding=embedding, signal=signal)


if __name__ == "__main__":
    main()
