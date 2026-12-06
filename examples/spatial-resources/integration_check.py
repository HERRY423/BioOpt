"""Replay integration comparisons on the checksum-pinned Harmony human cell-line example."""

import argparse
import json
from importlib.metadata import version
from pathlib import Path

import harmonypy
import numpy as np
import rdata
from bioopt_model.data import new_directory
from bioopt import fixtures, integration


def run(cache, out):
    source = Path(fixtures.fetch("harmony-cell-lines", cache)["path"])
    data = rdata.read_rda(source)["cell_lines"]
    metadata, pcs = data["meta_data"], data["scaled_pcs"]
    if not pcs.index.equals(metadata.index):
        raise ValueError("source PC rows and metadata differ")
    ids = metadata["cell_id"].to_numpy(dtype=str)
    labels = metadata["cell_type"].to_numpy(dtype=str)
    batches = metadata["dataset"].to_numpy(dtype=str)
    points = pcs.to_numpy(dtype=float)
    # The reference fit sees PCs and technical batch only.
    design = {"metadata": "metadata.npz", "labels": ["jurkat", "t293"], "k": 20, "alpha": .05,
              "min_mixing_acceptance": .50, "min_label_purity": .80, "max_mixing_drop": .05, "max_purity_drop": .05}
    with new_directory(out) as folder:
        cfg = folder / "integration.json"
        cfg.write_text(json.dumps(design, indent=2) + "\n", encoding="utf-8")
        np.savez(folder / "metadata.npz", ids=ids, labels=labels, batches=batches)
        corrected = harmonypy.run_harmony(points, metadata[["dataset"]].astype(object), "dataset", random_state=23,
                                          max_iter_harmony=10, verbose=False).Z_corr.T
        ref = folder / "reference.npz"
        np.savez(ref, ids=ids, embedding=corrected)
        # Stationary biological and batch labels always come from the independent metadata.
        _, batch_index = np.unique(batches, return_inverse=True)
        shift = (np.ptp(corrected, axis=0).sum() + 1.) * batch_index
        examples = {"reordered": -corrected, "uncorrected": points,
                    "batch_split": np.column_stack([corrected, shift]),
                    "cell_id_permutation": corrected[np.random.default_rng(29).permutation(len(ids))]}
        results = {}
        for name, embedded in examples.items():
            path = folder / (name + ".npz")
            np.savez(path, ids=ids[::-1], embedding=embedded[::-1])
            results[name] = integration.compare(ref, path, cfg)
        (folder / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        versions = {name: version(name) for name in ("rdata", "harmonypy", "numpy", "scipy", "scikit-learn", "pandas")}
        provenance = {"source": fixtures.verified("harmony-cell-lines", source), "versions": versions,
                      "fit": {"covariates": ["dataset"], "random_state": 23, "max_iter_harmony": 10}}
        (folder / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        verdicts = {name: result["status"] for name, result in results.items()}
        if verdicts["reordered"] != "pass" or any(verdicts[n] != "different" for n in ("batch_split", "cell_id_permutation")):
            raise ValueError(f"integration replay controls failed: {verdicts}")
        return verdicts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.cache, args.out)))
