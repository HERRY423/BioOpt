"""Challenge the spatial gate on two measured human DLPFC sections from spatialLIBD."""

import argparse
import hashlib
import json
import tempfile
import warnings
from pathlib import Path

import numpy as np
import rdata

from bioopt.stochastic import compare

FIXTURE = "db44d116a0fb8ad7982133bc6dbb0b163499181ffd77224d069952ef9bb4322b"
SEEDS = [11, 23, 37, 41, 53, 67, 79, 83]


def check_section(folder, ids, coords, labels, depth):
    # Freeze a symmetric three-neighbour graph in measured image coordinates.
    dist = np.sum((coords[:, None, :] - coords[None, :, :]) ** 2, axis=2)
    np.fill_diagonal(dist, np.inf)
    nearest = np.stack([np.lexsort((ids, row))[:3] for row in dist])
    edges = np.column_stack([np.repeat(np.arange(len(ids)), 3), nearest.ravel()])
    np.savez(folder / "graph.npz", ids=ids, edges=np.unique(np.sort(edges, axis=1), axis=0))
    config = folder / "gate.json"
    config.write_text(json.dumps({"graph": "graph.npz", "seeds": SEEDS, "metrics": {
        "boundary": {"min": 1}, "moran": {"max_delta": 1e-12}, "hotspot": {"fraction": .1, "min": 1},
        "local_moran": {"max_delta": 1e-12}}}))
    reference, good, shifted, local = [folder / k for k in ("reference", "reordered", "reversed", "swapped")]
    for path in (reference, good, shifted, local):
        path.mkdir()
    for seed in SEEDS:
        # Independent technical thinning conditional on the same measured section.
        signal = np.random.default_rng(seed).binomial(depth, .8)
        name = f"seed-{seed}.npz"
        np.savez(reference / name, ids=ids, labels=labels, signal=signal)
        np.savez(good / name, ids=ids[::-1], labels=labels[::-1], signal=signal[::-1])
        np.savez(shifted / name, ids=ids, labels=labels, signal=signal.max() - signal)
        order = np.lexsort((ids, signal))
        a, b = order[len(ids) // 10], order[3 * len(ids) // 4]
        swapped = signal.copy()
        swapped[[a, b]] = swapped[[b, a]]
        np.savez(local / name, ids=ids, labels=labels, signal=swapped)
    positive, negative = (compare(reference, p, config) for p in (good, shifted))
    moved = compare(reference, local, config)
    ok = (positive["status"] == "pass" and negative["status"] == "different"
          and negative["metrics"]["moran"]["passed"] and negative["metrics"]["boundary"]["passed"]
          and negative["metrics"]["local_moran"]["passed"]
          and not negative["metrics"]["hotspot"]["passed"] and moved["metrics"]["hotspot"]["passed"]
          and not moved["metrics"]["local_moran"]["passed"])
    return {"passed": ok, "spots": len(ids), "reordered": positive["metrics"], "reversed": negative["metrics"],
            "local_moran_coverage": positive["local_moran_coverage"], "swapped": moved["metrics"]}


def main(path):
    if hashlib.sha256(path.read_bytes()).hexdigest() != FIXTURE:
        raise ValueError("unexpected spatialLIBD fixture SHA-256")
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Missing constructor for R class.*")
        spe = rdata.read_rds(path)["spe"]
    col = spe.colData
    samples = col.listData["sample_id"]
    coords = np.asarray(spe.int_colData.listData["spatialCoords"], dtype=float)
    result = {}
    with tempfile.TemporaryDirectory() as tmp:
        for i, sample in enumerate(np.unique(samples)):
            folder = Path(tmp) / str(i)
            folder.mkdir()
            keep = samples == sample
            result[str(sample)] = check_section(
                folder, col.rownames[keep], coords[keep], col.listData["BayesSpace_harmony_09"][keep],
                col.listData["sum_umi"][keep].astype(int))
    print(json.dumps({"sha256": FIXTURE, "technical_seeds": SEEDS, "sections": result}, indent=2))
    return 0 if all(v["passed"] for v in result.values()) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    raise SystemExit(main(parser.parse_args().fixture))
