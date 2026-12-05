"""Select a frozen model on validation data, then evaluate the sealed test fold."""

import io
import json
import platform
import os
import sqlite3
import uuid
from tempfile import TemporaryDirectory
from contextlib import closing, contextmanager
from pathlib import Path

import numpy as np
from . import baselines
from . import network as net
import torch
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
    outputs = len(spec["target"]) if isinstance(spec["target"], list) else 1
    model = net.build(len(spec["features"]), selected["hidden"], outputs, selected.get("dropout", 0),
                      selected.get("layer_norm", False))
    model.load_state_dict({k: torch.from_numpy(weights[k]) for k in model.state_dict()}, strict=True)
    return model.eval()


def search(split, config, output):
    manifest, split_sha = split_manifest(split)
    config_bytes = config.read_bytes()
    spec = json.loads(config_bytes)
    metric = net.settings(spec, manifest)
    device = net.configure(spec, training=True)
    training_device = torch.device(spec["training_device"])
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
        baseline_check = None
        if "baseline_min_gain" in spec:
            stats.update(baselines.fit(train_x.numpy(), train_y, train_groups))
            validation_features = val_x.numpy()
            def baseline_check(predictions):
                return baselines.check(stats, validation_features, val_y, predictions, val_groups,
                                       spec["task"], spec["baseline_min_gain"])
        train_y = torch.from_numpy(train_y.astype(np.float32)).to(training_device)
        train_x, val_x = train_x.to(training_device), val_x.to(training_device)

        trials, best, selected, weights = [], None, None, None
        for candidate in spec["candidates"]:
            runs = []
            with TemporaryDirectory(dir=staged) as scratch:
                for seed in spec["seeds"]:
                    record, checkpoint = net.fit(candidate, seed, spec, metric, train_x, train_y, val_x, val_y, val_groups)
                    runs.append(record)
                    if checkpoint is not None:
                        np.savez(Path(scratch) / f"{seed}.npz", **checkpoint)
                scores = [r["validation_score"] for r in runs]
                median = float(np.median(scores)) if None not in scores else None
                trials.append({"candidate": candidate["name"], "runs": runs, "median_validation": median})
                if median is not None and (best is None or median > best):
                    # Closest rank to the median; configuration order breaks an even-grid tie.
                    ordered = sorted(scores)
                    central = ordered[(len(runs)-1)//2:len(runs)//2+1]
                    index = next(i for i, value in enumerate(scores) if value in central)
                    record = runs[index]
                    with np.load(Path(scratch) / f"{record['seed']}.npz", allow_pickle=False) as checkpoint:
                        proposed = dict(checkpoint)
                    if baseline_check is not None:
                        model = restore(spec, candidate, proposed).to(training_device)
                        pred = net.predict(model, val_x, net.policies(spec["inference"])[0])
                        trials[-1]["simple_baselines"] = baseline_check(pred)
                        if not trials[-1]["simple_baselines"]["passed"]:
                            continue
                    weights = proposed
                    best = median
                    selected = {**candidate, "seed": record["seed"], "epoch": record["best_epoch"],
                                "validation_score": scores[index], "median_validation": median}
        if selected is None:
            raise ValueError("no candidate met the validation criteria across seeds and configured baselines")
        model = restore(spec, selected, weights).to(device)
        val_x = val_x.to(device)
        profiles, policy, reference = net.benchmark(model, val_x, val_y, val_groups, metric, spec["inference"], baseline_check)
        chosen = net.predict(model, val_x, policy)
        np.savez(staged / "weights.npz", **weights, **stats)
        axes = {"outputs": spec["target"]} if isinstance(spec["target"], list) else {}
        np.savez(staged / "validation-reference.npz", ids=ids, values=reference, **axes)
        np.savez(staged / "validation-selected.npz", ids=ids, values=chosen, **axes)
        np.savez(staged / "validation-targets.npz", ids=ids, groups=groups, values=val_y, **axes)
        study = {"version": 1, "id": uuid.uuid4().hex, "split": str(split.resolve()), "split_sha256": split_sha,
                 "config_sha256": sha256(config_bytes), "spec": spec, "metric": metric, "trials": trials,
                 "selected": selected, "profiles": profiles, "policy": policy, "runtime": runtime(device), "training_runtime": runtime(training_device),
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
        keys = ["median", "mean", "scale"]
        if "baseline_min_gain" in study["spec"]:
            keys.extend(["target_mean", "linear_coef", "linear_intercept"])
        stats = {name: weights[name] for name in keys}
    return device, model.to(device), stats


def test_inputs(study, manifest, data, device, stats):
    spec, metric = study["spec"], study["metric"]
    rows = fold_rows(data, manifest, "test")
    x = net.transform(net.features(rows, spec["features"]), stats).to(device)
    y = net.labels(rows, spec)
    _, groups = identities(rows, manifest["id"], manifest["group"])
    units = groups if spec["unit"] == "group" else None
    quality(metric, y, y, units)
    return x, y, groups, stats


def evaluate(study, device, model, inputs):
    spec, metric = study["spec"], study["metric"]
    x, y, groups, stats = inputs
    units = groups if spec["unit"] == "group" else None
    reference_policy = net.policies(spec["inference"])[0]
    reference = net.predict(model, x, reference_policy)
    selected = reference if study["policy"] == reference_policy else net.predict(model, x, study["policy"])
    check = {"passed": False, "mode": metric if "max_drop" in spec["inference"] else "exact"}
    before = scores = None
    try:
        before = quality(metric, y, reference, units, "logits")
        scores = quality(metric, y, selected, units, "logits")
        check = net.prediction_gate(reference, selected, y, units, metric, spec["inference"])
    except UndefinedScore as exc:
        check["reason"] = str(exc)
    result = {"status": "pass" if check["passed"] else "different", "gate": check,
              "score": float(np.mean(scores)) if scores is not None else None,
              "reference_score": float(np.mean(before)) if before is not None else None,
              "metric": metric, "unit": spec["unit"], "samples": len(y), "groups": len(set(groups)),
              "policy": study["policy"], "runtime": runtime(device)}
    if "baseline_min_gain" in spec:
        comparison = baselines.check(stats, x.cpu().numpy(), y, selected, units, spec["task"], spec["baseline_min_gain"])
        result["simple_baselines"] = comparison
        if not comparison["passed"]:
            result["status"] = "different"
            check.update(passed=False, reason="did not beat both frozen simple baselines on every output")
    if y.ndim == 2:
        result.update(outputs=spec["target"], scores=scores, reference_scores=before)
    if spec["task"] == "binary":
        labels = y if units is None else y[np.unique(groups, return_index=True)[1]]
        positives = labels.sum(axis=0).astype(int)
        result["positive_units"] = positives.tolist()
        result["negative_units"] = (len(labels) - positives).tolist()
    if scores is not None and spec["bootstrap_repeats"]:
        intervals = [cluster_interval(metric, targets, pred, groups, spec["unit"], spec["bootstrap_repeats"],
                                      spec["seeds"][0], "logits") for targets, pred in
                     zip(y.reshape(len(y), -1).T, selected.reshape(len(y), -1).T)]
        if y.ndim == 1:
            result["uncertainty"] = intervals[0]
        else:
            result["uncertainty_by_output"] = dict(zip(spec["target"], intervals))
    return result


@contextmanager
def evaluation_lock(split):
    # The OS releases this lock on process death. Only the bound study may resume.
    with (split / "test-evaluation.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("test evaluation already started for this frozen study") from exc
        yield


def finalize(directory, split_override=None):
    study, digest, split, manifest = metadata(directory, split_override)
    with closing(sqlite3.connect(split / "test-receipt.sqlite3", timeout=30)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS evaluation (slot INTEGER PRIMARY KEY, study TEXT, result TEXT)")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT study, result FROM evaluation WHERE slot=1").fetchone()
        if row and row[0] != digest:
            raise ValueError("this test fold is already bound to a different frozen study")
        if row and row[1] is not None:
            result = json.loads(row[1])
            db.commit()
        else:
            with evaluation_lock(split):
                device, model, stats = deployment(directory, study)
                data = fold_bytes(split, manifest, "test")
                # Check only target identifiability before the claim, never model predictions.
                inputs = test_inputs(study, manifest, data, device, stats)
                if row is None:
                    db.execute("INSERT INTO evaluation VALUES (1, ?, NULL)", (digest,))
                db.commit()
                try:
                    result = evaluate(study, device, model, inputs)
                except (OSError, RuntimeError, MemoryError, ImportError) as exc:
                    raise ValueError(f"test execution interrupted; retry the same frozen study: {exc}") from exc
                except Exception as exc:
                    result = {"status": "error", "detail": f"test evaluation failed: {exc}"}
                result.update({"study_sha256": digest, "weights_sha256": study["weights_sha256"],
                               "test_sha256": manifest["folds"]["test"]["sha256"]})
                db.execute("UPDATE evaluation SET result=? WHERE slot=1 AND study=?", (json_bytes(result).decode(),digest))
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
    for col, blocked in sealed.get("blocking_values", {}).items():
        if any(not r.get(col, "").strip() for r in rows) or set(blocked).intersection(r[col] for r in rows):
            raise ValueError(f"missing or sealed test blocking identifiers in {col}")
    device, model, stats = deployment(directory, study)
    x = net.transform(net.features(rows, study["spec"]["features"]), stats).to(device)
    predictions = net.predict(model, x, study["policy"])
    buffer = io.BytesIO()
    axes = {"outputs": study["spec"]["target"]} if predictions.ndim == 2 else {}
    np.savez(buffer, ids=ids, values=predictions, **axes)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as destination:
        destination.write(buffer.getbuffer())
    return {"path": str(output.resolve()), "samples": len(ids)}
