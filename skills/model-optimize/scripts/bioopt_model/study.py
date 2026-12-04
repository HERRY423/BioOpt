"""Select a frozen model on validation data, then evaluate the sealed test fold."""

import io
import json
import platform
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import numpy as np
import torch

from . import network as net
from .data import (atomic_bytes, fold_bytes, fold_rows, identities, json_bytes, new_directory,
                   read_table, sha256, split_manifest)
from .metrics import UndefinedScore, cluster_interval, quality
from .report import markdown


def runtime(device):
    return {"python": platform.python_version(), "system": platform.platform(), "numpy": np.__version__,
            "torch": str(torch.__version__), "threads": torch.get_num_threads(), "device": str(device),
            "hardware": torch.cuda.get_device_name(device) if device.type == "cuda" else platform.machine(),
            "cuda_runtime": torch.version.cuda}


def restore(spec, selected, weights):
    model = net.build(len(spec["features"]), selected["hidden"])
    model.load_state_dict({k: torch.from_numpy(weights[k]) for k in model.state_dict()}, strict=True)
    return model.eval()


def search(split, config, output):
    manifest, split_sha = split_manifest(split)
    config_bytes = config.read_bytes()
    spec = json.loads(config_bytes)
    metric = net.settings(spec, manifest)
    device = net.configure(spec)
    with new_directory(output) as staged:
        train, val = [fold_rows(fold_bytes(split, manifest, name), manifest, name)
                      for name in ("train", "validation")]
        x = net.features(train, spec["features"])
        stats = net.preprocessing(x, spec["features"])
        train_x = net.transform(x, stats)
        val_x = net.transform(net.features(val, spec["features"]), stats)
        train_y, val_y = net.labels(train, spec), net.labels(val, spec)
        ids, groups = identities(val, manifest["id"], manifest["group"])
        val_groups = groups if spec["unit"] == "group" else None
        # Validate both learning and selection targets before starting the grid.
        train_groups = [r[manifest["group"]] for r in train] if spec["unit"] == "group" else None
        quality(metric, train_y, train_y, train_groups)
        quality(metric, val_y, val_y, val_groups)
        train_y = torch.from_numpy(train_y.astype(np.float32))

        trials, best, selected, weights = [], None, None, None
        for candidate in spec["candidates"]:
            runs, first_weights = [], None
            for seed in spec["seeds"]:
                record, state = net.fit(candidate, seed, spec, metric, train_x, train_y, val_x, val_y, val_groups)
                runs.append(record)
                if seed == spec["seeds"][0]:
                    first_weights = state
            scores = [r["validation_score"] for r in runs]
            median = float(np.median(scores)) if None not in scores else None
            trials.append({"candidate": candidate["name"], "runs": runs, "median_validation": median})
            if median is not None and (best is None or median > best):
                best, weights = median, first_weights
                selected = {**candidate, "seed": runs[0]["seed"], "epoch": runs[0]["best_epoch"],
                            "validation_score": scores[0], "median_validation": median}
        if selected is None:
            raise ValueError("no candidate produced a defined validation score for every training seed")
        model = restore(spec, selected, weights).to(device)
        val_x = val_x.to(device)
        profiles, policy, reference = net.benchmark(model, val_x, val_y, val_groups, metric, spec["inference"])
        chosen = net.predict(model, val_x, policy)
        np.savez(staged / "weights.npz", **weights, **stats)
        np.savez(staged / "validation-reference.npz", ids=ids, values=reference)
        np.savez(staged / "validation-selected.npz", ids=ids, values=chosen)
        np.savez(staged / "validation-targets.npz", ids=ids, groups=groups, values=val_y)
        study = {"version": 1, "id": uuid.uuid4().hex, "split": str(split.resolve()), "split_sha256": split_sha,
                 "config_sha256": sha256(config_bytes), "spec": spec, "metric": metric, "trials": trials,
                 "selected": selected, "profiles": profiles, "policy": policy, "runtime": runtime(device),
                 "weights_sha256": sha256((staged / "weights.npz").read_bytes())}
        data = json_bytes(study)
        (staged / "study.json").write_bytes(data)
        (staged / "study.sha256").write_bytes((sha256(data) + "\n").encode())
    return {"study": str(output.resolve()), "metric": metric, "unit": spec["unit"],
            "selected": selected, "policy": policy, "profiles": profiles}


def metadata(directory, split_override):
    data = (directory / "study.json").read_bytes()
    digest = sha256(data)
    if digest != (directory / "study.sha256").read_text(encoding="ascii").strip():
        raise ValueError("study.json changed after selection")
    study = json.loads(data)
    split = split_override or Path(study["split"])
    manifest, split_sha = split_manifest(split)
    if study.get("version") != 1 or split_sha != study["split_sha256"]:
        raise ValueError("study version or split fingerprint mismatch")
    return study, digest, split, manifest


def deployment(directory, study):
    raw = (directory / "weights.npz").read_bytes()
    if sha256(raw) != study["weights_sha256"]:
        raise ValueError("checkpoint SHA-256 mismatch")
    device = net.configure(study["spec"])
    with np.load(io.BytesIO(raw), allow_pickle=False) as weights:
        model = restore(study["spec"], study["selected"], weights)
        stats = {name: weights[name] for name in ("median", "mean", "scale")}
    return device, model.to(device), stats


def evaluate(study, manifest, data, device, model, stats):
    spec, metric = study["spec"], study["metric"]
    rows = fold_rows(data, manifest, "test")
    x = net.transform(net.features(rows, spec["features"]), stats).to(device)
    y = net.labels(rows, spec)
    _, groups = identities(rows, manifest["id"], manifest["group"])
    units = groups if spec["unit"] == "group" else None
    reference_policy = net.policies(spec["inference"])[0]
    reference = net.predict(model, x, reference_policy)
    selected = reference if study["policy"] == reference_policy else net.predict(model, x, study["policy"])
    check = net.prediction_gate(reference, selected, y, units, metric, spec["inference"])
    try:
        score = quality(metric, y, selected, units)[0]
    except UndefinedScore as exc:
        score, check = None, {"passed": False, "reason": str(exc), "mode": check["mode"]}
    result = {"status": "pass" if check["passed"] else "different", "gate": check, "score": score,
              "reference_score": quality(metric, y, reference, units)[0], "metric": metric, "unit": spec["unit"],
              "samples": len(rows), "groups": len(set(groups)), "policy": study["policy"], "runtime": runtime(device)}
    if spec["task"] == "binary":
        labels = y if units is None else y[np.unique(groups, return_index=True)[1]]
        result["positive_units"] = int(labels.sum())
        result["negative_units"] = len(labels) - result["positive_units"]
    if score is not None and spec["bootstrap_repeats"]:
        result["uncertainty"] = cluster_interval(metric, y, selected, groups, spec["unit"],
                                                 spec["bootstrap_repeats"], spec["seeds"][0])
    return result


def finalize(directory, split_override=None):
    study, digest, split, manifest = metadata(directory, split_override)
    # The receipt belongs to the split so a second study cannot shop for
    # another winner on the same sealed fold. SQLite serializes concurrent claims.
    with closing(sqlite3.connect(split / "test-receipt.sqlite3", timeout=30)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS evaluation (slot INTEGER PRIMARY KEY, study TEXT, result TEXT)")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT study, result FROM evaluation WHERE slot=1").fetchone()
        if row is not None:
            if row[0] != digest:
                raise ValueError("this test fold is already bound to a different frozen study")
            if row[1] is None:
                raise ValueError("test evaluation started and has no completed receipt yet")
            result = json.loads(row[1])
            db.commit()
        else:
            # A missing dependency, broken checkpoint or corrupt input is
            # repairable before any test labels are decoded or predictions made.
            device, model, stats = deployment(directory, study)
            data = fold_bytes(split, manifest, "test")
            db.execute("INSERT INTO evaluation VALUES (1, ?, NULL)", (digest,))
            db.commit()
            try:
                result = evaluate(study, manifest, data, device, model, stats)
            except Exception as exc:
                result = {"status": "error", "detail": f"test evaluation failed: {exc}"}
            result.update({"study_sha256": digest, "weights_sha256": study["weights_sha256"],
                           "test_sha256": manifest["folds"]["test"]["sha256"]})
            db.execute("UPDATE evaluation SET result=? WHERE slot=1", (json_bytes(result).decode(),))
            db.commit()
    atomic_bytes(directory / "final.json", json_bytes(result))
    atomic_bytes(directory / "report.md", markdown(study, result, manifest).encode("utf-8"))
    return result


def export_predictions(directory, source, output, split_override=None):
    study, _, split, manifest = metadata(directory, split_override)
    test = split / "test.tsv"
    if source.resolve() == test.resolve() or (test.exists() and source.samefile(test)):
        raise ValueError("the test table is reserved for finalize")
    _, rows = read_table(source.read_bytes(), "," if source.suffix.lower() == ".csv" else "\t")
    ids, groups = identities(rows, manifest["id"], manifest["group"])
    sealed = manifest["folds"]["test"]
    if set(ids).intersection(sealed["ids"]) or set(groups).intersection(sealed["groups"]):
        raise ValueError("test samples and groups are reserved for finalize")
    device, model, stats = deployment(directory, study)
    x = net.transform(net.features(rows, study["spec"]["features"]), stats).to(device)
    predictions = net.predict(model, x, study["policy"])
    buffer = io.BytesIO()
    np.savez(buffer, ids=ids, values=predictions)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as destination:
        destination.write(buffer.getbuffer())
    return {"path": str(output.resolve()), "samples": len(ids)}
