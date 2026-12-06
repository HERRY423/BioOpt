"""Small frozen tracking cases for a candidate's own scientific outputs."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

from . import fixtures, stochastic, table, variants
from .common import Difference, EDGE_CASES
SEEDS = [11, 23, 37, 41, 53, 67, 79, 83]


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def variant_cases(reference, fault):
    # A left-aligned deletion in a homopolymer and a singleton insertion among six called alleles.
    header = ('##fileformat=VCFv4.2\n##contig=<ID=chrT,length=16>\n'
              '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
              '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\tS3\n')
    deletion = "chrT\t1\t.\tCA\tC\t.\tPASS\t.\tGT\t0/1\t0/0\t./.\n"
    singleton = "chrT\t8\t.\tT\tTGG\t.\tPASS\t.\tGT\t0/0\t0/1\t0/0\n"
    (reference / "calls.vcf").write_bytes((header + deletion + singleton).encode())
    (fault / "calls.vcf").write_bytes((header + deletion).encode())
    fixture = fixtures.fetch("chr22-population-frequencies", reference)
    name = Path(fixture["path"]).name
    with (reference / name).open(encoding="utf-8") as src, (fault / name).open("w", encoding="utf-8") as dest:
        for line in src:
            # Swapping the population labels preserves each locus and its set of frequencies.
            fields = line.rstrip("\n").split("\t")
            fields[4] = {"AFR": "EUR", "EUR": "AFR"}.get(fields[4], fields[4])
            dest.write("\t".join(fields) + "\n")


def spatial_cases(inputs, reference, fault):
    ids = np.array([f"s{i:02}" for i in range(18)])
    signal = np.arange(len(ids), dtype=float)
    signal[6] = signal[0]
    np.savez(inputs / "graph.npz", ids=ids, edges=np.column_stack([np.arange(17), np.arange(1, 18)]))
    np.savez(inputs / "spatial.npz", ids=ids, signal=signal)
    write_json(inputs / "spatial.json", {"graph": "graph.npz", "seeds": SEEDS, "confidence": .9875, "metrics": {
        "moran": {"max_delta": 1e-10}, "hotspot": {"fraction": .15, "min": 1.0}, "local_moran": {"max_delta": .01}}})
    for dest in (reference, fault):
        (dest / "spatial").mkdir()
    for seed in SEEDS:
        rng = np.random.default_rng(seed)
        x = signal * rng.uniform(.9, 1.1) + rng.uniform(-.2, .2)
        moved = x.copy()
        moved[1:6] = x[1:6][::-1]
        for dest, values in ((reference, x), (fault, moved)):
            np.savez(dest / "spatial" / f"seed-{seed}.npz", ids=ids, signal=values)


def cluster_cases(inputs, reference, fault):
    labels = np.repeat([0, 1, 2], [120, 120, 3])
    ids = np.array([f"cell{i:03}" for i in range(len(labels))])
    stratum = [*ids[:3], *ids[-3:]]
    write_json(inputs / "minority-ids.json", stratum)
    write_json(inputs / "clustering.json", {"seeds": SEEDS, "confidence": .9875,
                                           "metrics": {"ari": {"min": .94}, "nmi": {"min": .90}}})
    for dest in (reference, fault):
        (dest / "clustering").mkdir()
    rng = np.random.default_rng(31)
    xy = np.asarray([[-3, 0], [3, 0], [-3, 2]])[labels] + rng.normal(0, .1, (len(ids), 2))
    np.savez(inputs / "cells.npz", ids=ids, embedding=xy)
    for seed in SEEDS:
        order = np.random.default_rng(seed).permutation(len(ids))
        for dest, output in ((reference, labels), (fault, np.where(labels == 2, 0, labels))):
            np.savez(dest / "clustering" / f"seed-{seed}.npz", ids=ids[order], labels=output[order])


def response_cases(inputs, reference, fault):
    outputs = [f"g{i:02}" for i in range(12)]
    ids = np.array(["a", "b", "c"])
    groups = ["common", "common", "small"]
    controls = 20 * np.arange(len(outputs))[None, :] + np.arange(len(ids))[:, None]
    observed = controls.copy()
    observed[:, :3] += [[-1, 2, 1], [-2, 3, 1], [2, -2, -1]]
    wrong = observed.copy()
    wrong[-1] = controls[-1]
    for path, values in ((inputs / "controls.npz", controls), (inputs / "observed.npz", observed),
                         (reference / "predictions.npz", observed), (fault / "predictions.npz", wrong)):
        np.savez(path, ids=ids, outputs=outputs, groups=groups, values=values)
    write_json(inputs / "panel.json", {"genes": outputs[:3], "min_delta_pearson": .9, "min_delta_spearman": .9,
                                       "max_delta_rmse": .1, "min_direction_agreement": 1.0})


def create(dest):
    dest = Path(dest).resolve()
    if dest.exists():
        raise ValueError("choose a new edge-suite directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "suite"
        inputs, reference, fault = (stage / name for name in ("inputs", "reference", "planted-faults"))
        for path in (inputs, reference, fault):
            path.mkdir(parents=True)
        (inputs / "reference.fa").write_bytes(b">chrT\nCAAAAAGTTCCGTACG\n")
        variant_cases(reference, fault)
        cluster_cases(inputs, reference, fault)
        spatial_cases(inputs, reference, fault)
        response_cases(inputs, reference, fault)
        stage.rename(dest)
    return {"path": str(dest), "cases": EDGE_CASES, "seeds": SEEDS}


def check_case(root, candidate, name):
    inputs, reference = root / "inputs", root / "reference"
    if name == "variants":
        return variants.compare(reference / "calls.vcf", candidate / "calls.vcf", pre_normalized=True)
    if name == "population":
        filename = fixtures.entry_for("chr22-population-frequencies")["filename"]
        fixtures.verified("chr22-population-frequencies", reference / filename)
        return table.compare(reference / filename, candidate / filename, ["chrom", "pos", "ref", "alt", "population"],
                             ["frequency"], "tsv")
    if name == "clustering":
        args = (reference / name, candidate / name, inputs / "clustering.json")
        stratum = json.loads((inputs / "minority-ids.json").read_text(encoding="utf-8"))
        full, rare = stochastic.compare(*args), stochastic.compare(*args, cluster_ids=stratum)
        return {"status": "pass" if full["status"] == rare["status"] == "pass" else "different",
                "all_cells": full, "minority_neighbours": rare}
    if name == "spatial":
        return stochastic.compare(reference / name, candidate / name, inputs / "spatial.json")
    try:
        from bioopt_model.response import compare_response
    except ModuleNotFoundError as exc:
        sibling = Path(__file__).resolve().parents[3] / "model-optimize" / "scripts"
        if exc.name != "bioopt_model" or not sibling.is_dir():
            raise
        sys.path.insert(0, str(sibling))
        try:
            from bioopt_model.response import compare_response
        finally:
            sys.path.remove(str(sibling))
    return compare_response(reference / "predictions.npz", candidate / "predictions.npz", inputs / "observed.npz",
                            inputs / "controls.npz", inputs / "panel.json")


def check(root, candidate, selected=EDGE_CASES):
    results = {}
    for name in selected:
        try:
            result = check_case(root, candidate, name)
            results[name] = {"status": "pass", **result}
        except Difference as exc:
            results[name] = {"status": "different", "detail": str(exc)}
    return {"status": "pass" if all(r["status"] == "pass" for r in results.values()) else "different", "cases": results}


def prove():
    with TemporaryDirectory() as temp:
        root = Path(temp) / "suite"
        create(root)
        control = check(root, root / "reference")
        fault = check(root, root / "planted-faults")
        if (control["status"] != "pass" or any(r["status"] != "different" for r in fault["cases"].values())
                or fault["cases"]["clustering"]["all_cells"]["status"] != "pass"
                or not all(fault["cases"]["spatial"]["metrics"][k]["passed"] for k in ("moran", "hotspot"))
                or not fault["cases"]["response"]["conditions"]["common"]["candidate"]["passed"]):
            raise Difference("an edge-suite control or selective planted fault did not reproduce")
        return {"gate": "edge-suite", "control": control, "planted_faults": fault}
