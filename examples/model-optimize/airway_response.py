"""Replay a donor identity fault on the four paired GSE52778 airway cell lines."""

import argparse
import csv
import json
from pathlib import Path

import numpy as np
from bioopt_model.data import new_directory
from bioopt import fixtures
from bioopt_model.response import compare_response


def run(cache, output):
    # Select genes using only the control samples, before inspecting treated values.
    meta = Path(fixtures.fetch("airway-metadata", cache)["path"])
    counts = Path(fixtures.fetch("airway-counts", cache)["path"])
    with meta.open(encoding="utf-8", newline="") as stream:
        pairs = {}
        for row in csv.DictReader(stream):
            pair = pairs.setdefault(row["celltype"], {})
            if row["dex"] in pair:
                raise ValueError("duplicate donor/treatment assignment")
            pair[row["dex"]] = row["id"]
    donors = sorted(pairs)
    untreated = [pairs[d]["control"] for d in donors]
    treated = [pairs[d]["treated"] for d in donors]
    with counts.open(encoding="utf-8", newline="") as stream:
        # The registered CSV is in gene-ID order.
        selected = []
        for row in csv.DictReader(stream):
            if min(float(row[s]) for s in untreated) >= 10:
                selected.append(row)
                if len(selected) == 32:
                    break
    if len(selected) != 32:
        raise ValueError("incomplete prespecified control-expressed panel")
    genes = np.array([row["ensgene"] for row in selected])
    def matrix(samples):
        return np.log2(1 + np.array([[float(row[s]) for row in selected] for s in samples]))
    controls, truth = matrix(untreated), matrix(treated)
    with new_directory(output) as folder:
        inputs = {"ids": np.array(treated), "outputs": genes}
        np.savez(folder / "targets.npz", **inputs, donors=donors, groups=["dex"] * len(donors), values=truth)
        np.savez(folder / "controls.npz", **inputs, values=controls)
        np.savez(folder / "reference.npz", **inputs, values=truth)
        np.savez(folder / "reordered.npz", ids=treated[::-1], outputs=genes[::-1], values=truth[::-1, ::-1])
        # Rotate deltas across donors. This holds every gene's condition mean fixed.
        np.savez(folder / "swapped.npz", **inputs, values=controls + np.roll(truth - controls, 1, axis=0))
        panel = {"genes": genes.tolist(), "min_delta_pearson": .99, "min_delta_spearman": .98,
                 "min_direction_agreement": .95, "max_delta_rmse": .05, "required_conditions": ["dex"]}
        results = {}
        designs = {"pooled": panel, "donor": {**panel, "donor_gate": {"min_donors": 4, "min_passing_fraction": 1}},
                   "population": {**panel, "donor_gate": {"min_donors": 4, "min_passing_fraction": .80, "confidence": .95}}}
        for name, rule in designs.items():
            path = folder / (name + ".json")
            path.write_text(json.dumps(rule, indent=2) + "\n", encoding="utf-8")
            for candidate in ("reordered", "swapped"):
                result = compare_response(folder / "reference.npz", folder / (candidate + ".npz"), folder / "targets.npz",
                                          folder / "controls.npz", path)
                results[name + "_" + candidate] = result
        (folder / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        provenance = {"counts": fixtures.verified("airway-counts", counts), "metadata": fixtures.verified("airway-metadata", meta),
                      "scale": "log2(1 + supplied count)", "control_sample_ids": untreated, "treated_sample_ids": treated}
        (folder / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        verdicts = {name: result["status"] for name, result in results.items()}
        if verdicts != {"pooled_reordered": "pass", "pooled_swapped": "pass", "donor_reordered": "pass", "donor_swapped": "different",
                       "population_reordered": "different", "population_swapped": "different"}:
            raise ValueError(f"airway controls failed: {verdicts}")
        return verdicts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.cache, args.out)))
