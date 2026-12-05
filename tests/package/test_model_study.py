"""Run real PyTorch studies and exercise the one-shot test receipt."""

import csv
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from bioopt_model import data


def test_constant_decimal_feature_uses_unit_scale():
    np = pytest.importorskip("numpy")
    pytest.importorskip("torch")
    from bioopt_model import network
    measurements = np.full((17, 1), 0.1)
    stats = network.preprocessing(measurements, ["x"])
    assert stats["scale"].tolist() == [1.0]
    assert (network.transform(measurements, stats).numpy() == 0).all()


def setup_study(root, task="binary"):
    np = pytest.importorskip("numpy")
    pytest.importorskip("torch")
    from bioopt_model import study
    source, split, run = root / "source.tsv", root / "split", root / "run"
    train_x = []
    with source.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(["id", "subject", "x", "aux", "outcome"])
        for g in range(14):
            for rep in range(3):
                target = g % 2 if task == "binary" else g / 14
                x = "" if g == 0 and rep == 0 else (target * 3 + rep / 10 + (g >= 6) * 4)
                writer.writerow([f"s{g}_{rep}", f"d{g}", x, g / 10 + rep / 100, target])
                if g < 6:
                    train_x.append(float(x) if x != "" else np.nan)
    manifest = data.split(source, split, "id", "subject", 11, [f"d{i}" for i in range(6, 10)],
                          [f"d{i}" for i in range(10, 14)])
    spec = {"task": task, "target": "outcome", "features": ["x", "aux"], "unit": "group",
            "seeds": [7, 11], "epochs": 6, "patience": 3, "bootstrap_repeats": 40,
            "candidates": [{"name": "A", "hidden": [8], "lr": 0.01}, {"name": "B", "hidden": [8, 4]}],
            "inference": {"batch_sizes": [8], "warmup": 1, "repeats": 3}}
    if task == "regression":
        spec["inference"]["max_drop"] = 0.005
    config = root / "config.json"
    config.write_text(json.dumps(spec), encoding="utf-8")
    test = split / "test.tsv"
    parked = root / "unavailable"
    test.rename(parked)
    try:
        result = study.search(split, config, run)
    finally:
        parked.rename(test)
    assert result["selected"]["seed"] == 7
    raw = json.loads((run / "study.json").read_bytes())
    assert len(raw["trials"]) == 2 and all(len(t["runs"]) == 2 for t in raw["trials"])
    scores = [row["median_validation"] for row in raw["trials"]]
    assert raw["selected"]["median_validation"] == max(s for s in scores if s is not None)
    assert len(raw["profiles"][0]["times_ms"]) == 3 and raw["profiles"][0]["samples_per_second"] > 0
    median = np.nanmedian(train_x)
    with np.load(run / "weights.npz", allow_pickle=False) as weights:
        assert weights["median"][0] == pytest.approx(median)
        assert weights["mean"][0] == pytest.approx(np.nan_to_num(train_x, nan=median).mean())
    assert not (split / "test-receipt.sqlite3").exists()
    return split, config, run, manifest


def test_training_inference_and_repair_before_unsealing(tmp_path):
    split, _, run, _ = setup_study(tmp_path)
    from bioopt_model import study
    from bioopt_model.metrics import compare
    out = tmp_path / "inference.npz"
    study.export_predictions(run, split / "validation.tsv", out)
    assert compare(run / "validation-selected.npz", out)["passed"]
    test = split / "test.tsv"
    with pytest.raises(ValueError, match="reserved"):
        study.export_predictions(run, test, tmp_path / "blocked.npz")
    copy = tmp_path / "renamed.tsv"
    copy.write_bytes(test.read_bytes())
    with pytest.raises(ValueError, match="reserved"):
        study.export_predictions(run, copy, tmp_path / "blocked.npz")
    for path in (run / "weights.npz", test):
        original = path.read_bytes()
        path.write_bytes(b"truncated")
        with pytest.raises(ValueError, match="SHA-256"):
            study.finalize(run)
        path.write_bytes(original)
    result = study.finalize(run)
    assert result["status"] == "pass" and result["positive_units"] == result["negative_units"] == 2
    assert result["uncertainty"]["groups"] == 4 and result["samples"] == 12
    assert result["gate"]["mode"] == "exact"
    test.unlink()
    (run / "final.json").unlink()
    assert study.finalize(run) == result and json.loads((run / "final.json").read_bytes()) == result
    assert (run / "report.md").is_file()


def test_final_evaluation_serializes_claims_and_rejects_another_model(tmp_path, monkeypatch):
    split, config, run, _ = setup_study(tmp_path, task="regression")
    from bioopt_model import study
    other = tmp_path / "other"
    study.search(split, config, other)
    entered, release = Event(), Event()
    evaluations = []
    evaluate = study.evaluate

    def blocking(*args):
        evaluations.append(True)
        entered.set()
        assert release.wait(15)
        return evaluate(*args)

    monkeypatch.setattr(study, "evaluate", blocking)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(study.finalize, run)
        try:
            assert entered.wait(15)
            with pytest.raises(ValueError, match="started"):
                study.finalize(run)
            with pytest.raises(ValueError, match="different frozen study"):
                study.finalize(other)
        finally:
            release.set()
        result = first.result(timeout=15)
    assert evaluations == [True] and result["status"] == "pass" and result["gate"]["mode"] == "pearson"
    assert study.finalize(run) == result and evaluations == [True]


def test_terminal_error_is_replayed_and_stale_claim_is_recoverable(tmp_path, monkeypatch):
    split, _, run, _ = setup_study(tmp_path)
    from bioopt_model import study

    def failed(*args):
        raise ValueError("invalid held-out targets")

    monkeypatch.setattr(study, "evaluate", failed)
    result = study.finalize(run)
    assert result["status"] == "error" and "invalid held-out targets" in result["detail"]
    with monkeypatch.context() as m:
        m.setattr(study, "fold_bytes", lambda *a: pytest.fail("test reread"))
        assert study.finalize(run) == result
    # Reproduce the durable receipt left if a process died after the claim.
    with closing(sqlite3.connect(split / "test-receipt.sqlite3")) as db:
        db.execute("UPDATE evaluation SET result=NULL")
        db.commit()
    assert study.finalize(run) == result


def test_transient_error_preserves_test_binding_for_retry(tmp_path, monkeypatch):
    split, config, run, _ = setup_study(tmp_path)
    from bioopt_model import study
    other = tmp_path / "other"
    study.search(split, config, other)
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("temporary device error")
        patch.setattr(study, "evaluate", interrupted)
        with pytest.raises(ValueError, match="retry the same frozen study"):
            study.finalize(run)
    with pytest.raises(ValueError, match="different frozen study"):
        study.finalize(other)
    result = study.finalize(run)
    assert result["status"] == "pass" and study.finalize(run) == result
