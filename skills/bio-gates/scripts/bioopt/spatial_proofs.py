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
    return {"gate": "stochastic", "local_fault": local_fault, "reversed_signal": reversed_metrics, "positive_control": control["metrics"],
            "detected": fault["metrics"], "seeds": len(seeds)}
