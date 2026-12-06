"""Positive controls and domain-specific faults for stochastic and storage gates."""

import json
from shutil import copytree

from .common import Difference


def arrow_cases(root):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from . import columnar
    table = pa.table({"cell": ["01", "02", "03"], "expression": pa.array([1.0, None, float("nan")])})
    expected, good = root / "reference.parquet", root / "candidate.arrow"
    pq.write_table(table, expected, row_group_size=1)
    with pa.ipc.new_stream(str(good), table.schema) as writer:
        writer.write_table(table, max_chunksize=2)
    changed = root / "filled.parquet"
    pq.write_table(table.set_column(1, table.field(1), pa.array([1.0, 0.0, float("nan")])), changed)
    return columnar.compare, expected, good, {"null filled with zero": changed}


def spatial_cases(root):
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq
    import zarr
    from . import spatial_store
    expected, good = root / "expected.zarr", root / "good.zarr"
    for path, chunks in ((expected, (1, 4)), (good, (2, 2))):
        group = zarr.open_group(str(path), mode="w")
        labels = group.create_group("labels").create_group("tissue")
        labels.attrs["coordinateTransformations"] = [{"type": "scale", "scale": [2, 2]}]
        values = np.arange(8, dtype=np.int32).reshape(2, 4)
        if hasattr(labels, "create_array"):
            labels.create_array("0", data=values, chunks=chunks)
        else:
            labels.create_dataset("0", data=values, chunks=chunks)
        group.create_group("points").create_group("cells")
        pq.write_table(pa.table({"x": [2, 5], "y": [4, 7]}), path / "points/cells/points.parquet")
    changed = root / "transform.zarr"
    copytree(good, changed)
    zarr.open_group(str(changed), mode="a")["labels/tissue"].attrs["coordinateTransformations"] = []
    changed_points = root / "points.zarr"
    copytree(good, changed_points)
    pq.write_table(pa.table({"x": [2, 6], "y": [4, 7]}), changed_points / "points/cells/points.parquet")
    return spatial_store.compare, expected, good, {"changed physical coordinates": changed,
                                                 "changed Parquet point": changed_points}


def stochastic_proof(root):
    import numpy as np
    from . import stochastic
    expected, good, bad, reversed_signal = [root / name for name in ("reference", "equivalent", "shuffled", "reversed")]
    for path in (expected, good, bad, reversed_signal):
        path.mkdir()
    moved_local = root / "moved-local"
    moved_local.mkdir()
    ids = np.array([f"cell{i:02}" for i in range(18)])
    labels = np.repeat([0, 1, 2], 6)
    signal = np.arange(18, dtype=float)
    signal[6] = signal[0]
    moved = signal.copy()
    moved[1:6] = signal[1:6][::-1]
    edges = np.column_stack([np.arange(17), np.arange(1, 18)])
    np.savez(root / "graph.npz", ids=ids, edges=edges)
    seeds = list(range(8))
    rules = {"ari": {"min": 0.9}, "nmi": {"min": 0.9}, "knn": {"min": 0.9, "k": 3},
             "boundary": {"min": 0.9}, "moran": {"max_delta": 0.05}, "hotspot": {"fraction": 0.15, "min": 0.8}, "local_moran": {"max_delta": 0.05}}
    spec = root / "config.json"
    spec.write_text(json.dumps({"metrics": rules, "seeds": seeds, "graph": "graph.npz"}), encoding="utf-8")
    for seed in seeds:
        rng = np.random.default_rng(seed)
        xy = np.column_stack([signal, rng.normal(0, 0.1, len(ids))])
        scramble = rng.permutation(len(ids))
        name = f"seed-{seed}.npz"
        np.savez(expected / name, ids=ids, embedding=xy, labels=labels, signal=signal)
        np.savez(good / name, ids=ids[::-1], embedding=-xy[::-1], labels=7-labels[::-1], signal=2 * signal[::-1] + 3)
        np.savez(reversed_signal / name, ids=ids, embedding=xy, labels=labels, signal=-signal)
        np.savez(moved_local / name, ids=ids, embedding=xy, labels=labels, signal=moved)
        np.savez(bad / name, ids=ids, embedding=xy[scramble], labels=labels[scramble], signal=signal[scramble])
    control = stochastic.compare(expected, good, spec)
    fault = stochastic.compare(expected, bad, spec)
    if control["status"] != "pass" or any(m["passed"] for m in fault["metrics"].values()):
        raise Difference("stochastic positive control or shuffled-output challenge failed")
    reversed_metrics = stochastic.compare(expected, reversed_signal, spec)["metrics"]
    if reversed_metrics["hotspot"]["passed"] or not all(v["passed"] for k, v in reversed_metrics.items() if k != "hotspot"):
        raise Difference("the localized hotspot challenge failed")
    local_fault = stochastic.compare(expected, moved_local, spec)["metrics"]
    if local_fault["local_moran"]["passed"] or not all(v["passed"] for k, v in local_fault.items() if k != "local_moran"):
        raise Difference("local Moran did not isolate the relocated neighbourhood fault")
    regional = root / "regional"
    regional.mkdir()
    return {"gate": "stochastic", "small_region": regional_proof(regional), "local_fault": local_fault, "reversed_signal": reversed_metrics, "positive_control": control["metrics"],
            "detected": fault["metrics"], "seeds": len(seeds)}


def integration_proof(root):
    import numpy as np
    from . import integration

    # Every cell type has all three batches. Interleave batches along each line.
    cells = np.arange(144)
    label, origins = np.repeat(["type-A", "type-B"], len(cells)), np.tile(cells % 3, 2)
    ids = np.array([f"c{i:04}" for i in range(len(label))])
    x = np.tile(cells, 2).astype(float)
    y = np.repeat([0, 1000], len(cells))
    points = np.column_stack([x, y])
    meta = root / "metadata.npz"
    np.savez(meta, ids=ids, batches=origins.astype(str), labels=label)
    design = {"metadata": meta.name, "labels": ["type-A", "type-B"], "k": 12, "alpha": .05,
              "min_mixing_acceptance": .80, "min_label_purity": .85, "max_mixing_drop": .1, "max_purity_drop": .1}
    config = root / "integration.json"
    config.write_text(json.dumps(design), encoding="utf-8")
    reference = root / "reference.npz"
    np.savez(reference, ids=ids, embedding=points)
    def check(name, embedding):
        path = root / (name + ".npz")
        np.savez(path, ids=ids[::-1], embedding=embedding[::-1])
        return integration.compare(reference, path, config)
    control = check("rigid", np.column_stack([-y, x]))
    batch = check("batch-split", np.column_stack([x, y + 250 * origins]))
    biology = check("type-loss", np.column_stack([x, y / 10000]))
    def every_check(result, name, desired):
        return all(s["checks"][name] == desired for rows in result["strata"].values() for s in rows.values())
    if (control["status"] != "pass" or not every_check(batch, "mixing", False) or not every_check(batch, "purity", True)
            or not every_check(biology, "mixing", True) or not every_check(biology, "purity", False)):
        raise Difference("integration positive control or selective batch/biology challenge failed")
    return {"gate": "integration", "control": control, "batch_separation": batch, "type_loss": biology}


def regional_proof(root):
    import numpy as np
    from . import stochastic

    # A rigid rotation of values around the small ring preserves its global edge products.
    n, rare = 1024, 8
    ids = np.array([f"s{i:04}" for i in range(n)])
    regions = np.where(np.arange(n) < rare, "island", "main")
    index = np.arange(n)
    dest = (index + 1) % n
    dest[[rare - 1, n - 1]] = [0, rare]
    np.savez(root / "graph.npz", ids=ids, edges=np.column_stack([index, dest]), regions=regions)
    base = (10 + index % 7).astype(float)
    base[:rare] = [2, 0, 4, 1, 5, -2, -1, 3]
    moved = base.copy()
    moved[:rare] = np.roll(base[:rare], 2)
    expected, actual = root / "baseline", root / "relocated"
    expected.mkdir()
    actual.mkdir()
    seeds = list(range(8))
    for seed in seeds:
        for path, signal in ((expected, base), (actual, moved)):
            np.savez(path / f"seed-{seed}.npz", ids=ids, signal=signal + seed)
    def assess(rule):
        config = root / "spatial.json"
        metrics = {"moran": {"max_delta": 1e-9}, "hotspot": {"fraction": .1, "min": 1},
                   "local_moran": {"max_delta": .05, "sample_seed": 173, **rule}}
        config.write_text(json.dumps({"graph": "graph.npz", "seeds": seeds, "metrics": metrics}), encoding="utf-8")
        return stochastic.compare(expected, actual, config)
    uniform = assess({"max_sites": 16})
    stratified = assess({"region_sites": {"main": 8, "island": 8}})
    if (uniform["status"] != "pass" or stratified["metrics"]["local_moran"]["passed"]
            or not all(stratified["metrics"][k]["passed"] for k in ("moran", "hotspot"))
            or any(r["local_moran_by_region"]["main"] > 1e-9 for r in stratified["runs"])):
        raise Difference("regional local Moran did not isolate the small-region fault")
    return {"uniform": uniform["metrics"], "stratified": stratified["metrics"],
            "coverage": stratified["local_moran_coverage"], "first_seed": stratified["runs"][0]}
