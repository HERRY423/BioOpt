"""Partition and tensor contracts shared by the model CLI and model studies."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from auto_optimize import cli as installer
from bioopt.cli import main
from bioopt_model import data


def command(capsys, *args, code=0):
    assert main(["model", *map(str, args)]) == code
    return json.loads(capsys.readouterr().out)


def test_groups_are_disjoint_and_assignment_is_order_independent(tmp_path):
    source = tmp_path / "expression.csv"
    header = "id,chr,x\n"
    rows = [f"{g}_{i},chr{g},{i}\n" for g in range(10) for i in range(g + 1)]
    source.write_text(header + "".join(rows), encoding="utf-8")
    a = data.split(source, tmp_path / "a", "id", "chr", 4, [], [])
    source.write_text(header + "".join(reversed(rows)), encoding="utf-8")
    b = data.split(source, tmp_path / "b", "id", "chr", 4, [], [])
    for name in data.FOLDS:
        x, y = a["folds"][name], b["folds"][name]
        assert x["groups"] == y["groups"] and set(x["ids"]) == set(y["ids"])
    all_groups = [g for entry in a["folds"].values() for g in entry["groups"]]
    assert len(all_groups) == len(set(all_groups)) == 10
    assert sum(f["rows"] for f in a["folds"].values()) == len(rows)
    with pytest.raises(ValueError, match="already exists"):
        data.split(source, tmp_path / "a", "id", "chr", 4, [], [])
    for val, test in ((["chr2"], []), (["chr1"], ["chr1"]), (["bad"], ["chr2"])):
        with pytest.raises(ValueError, match="disjoint"):
            data.split(source, tmp_path / "bad", "id", "chr", 4, val, test)
    source.write_text(header + "".join(rows) + rows[0], encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        data.split(source, tmp_path / "bad", "id", "chr", 4, [], [])
    assert not (tmp_path / "bad").exists()


@pytest.mark.parametrize("client", installer.CLIENTS)
def test_script_in_each_installed_model_skill_works_without_site_packages(tmp_path, client):
    skills = tmp_path / "client skills"
    assert installer.main(["install", "--client", client, "model-optimize", "-d", str(skills)]) == 0
    source = tmp_path / "samples.tsv"
    source.write_bytes(b"sample\tfamily\na\tA\nb\tB\nc\tC\n")
    p = subprocess.run([sys.executable, "-E", "-s", "-S", str(skills / "model-optimize/scripts/model_opt.py"),
                        "split", str(source), "--id", "sample", "--group", "family", "--out", str(tmp_path / "split")],
                       capture_output=True, check=True, text=True)
    assert json.loads(p.stdout)["folds"]["test"] == {"samples": 1, "groups": 1}


def test_exact_predictions_keep_dtype_axes_ids_and_bits(tmp_path, capsys):
    np = pytest.importorskip("numpy")
    ref, actual = tmp_path / "ref.npz", tmp_path / "out.npz"
    ids = np.array(["001", "002", "003"])
    vals = np.array([[2, -0.0], [1, 2], [4, 8]], dtype="float32")
    cols = ["A", "B"]
    np.savez(ref, ids=ids, values=vals, outputs=cols)
    np.savez(actual, ids=ids[::-1], values=vals[::-1], outputs=cols)
    assert command(capsys, "compare", ref, actual)["passed"]
    for keys, values, outputs in ((ids[::-1], vals, cols), (ids, vals + 0.0, cols),
                                  (ids, vals.astype("float64"), cols), (ids, vals, cols[::-1]),
                                  (ids[:2], vals[:2], cols)):
        np.savez(actual, ids=keys, values=values, outputs=outputs)
        assert not command(capsys, "compare", ref, actual, code=1)["passed"]
    for keys, values in ((["a", "a", "a"], vals), (ids, vals * np.nan), (ids.astype(object), vals)):
        np.savez(actual, ids=keys, values=values, outputs=cols)
        assert command(capsys, "compare", ref, actual, code=2)["status"] == "error"


def test_auc_drop_is_against_independent_targets_for_each_output(tmp_path, capsys):
    np = pytest.importorskip("numpy")
    ref, actual, truth = [tmp_path / name for name in ("ref.npz", "out.npz", "truth.npz")]
    vals = np.array([[0, 0], [0, 0], [1, 1], [1, 1]])
    ids = np.array(["z", "a", "b", "c"])
    np.savez(ref, ids=ids, values=vals, outputs=["x", "y"])
    np.savez(truth, ids=ids[::-1], values=vals[::-1], groups=["d1", "d1", "d2", "d2"], outputs=["x", "y"])
    np.savez(actual, ids=ids, values=np.column_stack([vals[:, 0], 1 - vals[:, 1]]), outputs=["x", "y"])
    args = ("compare", ref, actual, "--metric", "auroc", "--targets", truth, "--unit", "group")
    result = command(capsys, *args, "--max-drop", 0.5, code=1)
    assert result["baseline"] == [1, 1] and result["drop"] == [0, 1] and result["scoring_units"] == 2
    tie = np.column_stack([vals[:, 0], np.zeros(4)])
    np.savez(actual, ids=ids, values=tie, outputs=["x", "y"])
    assert command(capsys, *args, "--max-drop", 0.5)["candidate"] == [1, 0.5]
    for extra in ([], ["--max-drop", "nan"], ["--max-drop", "-0.01"]):
        command(capsys, *args, *extra, code=2)
    np.savez(truth, ids=ids, values=vals, groups=["d", "e", "d", "e"], outputs=["x", "y"])
    assert "one target" in command(capsys, *args, "--max-drop", 0, code=2)["detail"]


def test_pearson_constants_and_group_bootstrap(tmp_path, capsys):
    np = pytest.importorskip("numpy")
    from bioopt_model.metrics import cluster_interval
    ref, actual, truth = [tmp_path / name for name in ("a.npz", "b.npz", "y.npz")]
    ids = ["a", "b", "c", "d"]
    y = np.array([-1., 1., 2., 3.])
    for path, vals in ((ref, y), (actual, -y), (truth, y)):
        np.savez(path, ids=ids, values=vals)
    args = ("compare", ref, actual, "--metric", "pearson", "--targets", truth, "--max-drop", "0.01")
    assert command(capsys, *args, code=1)["drop"][0] == pytest.approx(2)
    np.savez(actual, ids=ids, values=np.zeros(4))
    assert "constant" in command(capsys, *args, code=1)["reason"]
    np.savez(truth, ids=ids, values=np.ones(4))
    command(capsys, *args, code=2)
    groups = np.repeat(np.array(ids), 5)
    ci = cluster_interval("pearson", np.repeat(y, 5), np.repeat(y * 2, 5), groups, "group", 80, 11)
    assert ci["interval"] == pytest.approx([1, 1]) and ci["groups"] == 4 and 0 < ci["defined"] <= 80


def test_group_scores_for_extreme_finite_predictions():
    np = pytest.importorskip("numpy")
    from bioopt_model.metrics import cluster_interval, quality
    y = np.repeat([0, 0, 1, 1], 3)
    groups = np.repeat(["a", "b", "c", "d"], 3)
    largest = np.finfo(np.longdouble).max
    scores = np.where(y, largest, largest / 2)
    assert quality("auroc", y, scores, groups) == [1]
    assert quality("pearson", scores, scores, groups) == pytest.approx([1])
    ci = cluster_interval("auroc", y, scores, groups, "group", 80, 11)
    assert ci["interval"] == [1, 1]


def test_matched_response_gate_rejects_silent_loss_in_one_condition(tmp_path, capsys):
    np = pytest.importorskip("numpy")
    genes = np.array([f"g{i}" for i in range(1000)])
    ids = np.array(["a1", "a2", "b1", "b2"])
    labels = ["a", "a", "b", "b"]
    controls = np.tile(np.arange(len(genes), dtype=float), (4, 1)) + np.arange(4)[:, None]
    targets = controls.copy()
    targets[:, :3] += [[2, -1, 3], [2, -1, 3], [-2, 4, 1], [-2, 4, 1]]
    panel = tmp_path / "panel.json"
    panel.write_text(json.dumps({"genes": ["g0", "g1", "g2"], "min_delta_pearson": .95,
                                 "max_delta_rmse": .25, "min_direction_agreement": 1}))
    def save(name, values, reverse=False):
        path = tmp_path / (name + ".npz")
        order = slice(None, None, -1 if reverse else 1)
        np.savez(path, ids=ids[order], values=values[order, order], outputs=genes[order], groups=np.array(labels)[order])
        return path

    expected = save("expected", targets)
    actual = save("actual", targets, True)
    args = ("--controls", save("controls", controls, True), "--targets", save("observed", targets), "--panel", panel)
    good = command(capsys, "response", expected, actual, *args)
    assert good["conditions"]["b"]["candidate"]["delta_pearson"] == pytest.approx(1)
    assert len(good["sha256"]["panel"]) == 64
    collapsed = targets.copy()
    collapsed[2:] = controls[2:]
    assert np.corrcoef(targets.ravel(), collapsed.ravel())[0, 1] > .999
    save("actual", collapsed, True)
    bad = command(capsys, "response", expected, actual, *args, code=1)
    assert bad["conditions"]["a"]["candidate"]["passed"]
    b = bad["conditions"]["b"]["candidate"]
    assert not b["passed"] and b["delta_pearson"] is None and b["direction_agreement"] == 0
    save("observed", controls)
    assert "no between-gene variation" in command(capsys, "response", expected, actual, *args, code=2)["detail"]


def test_response_donor_identity_comes_from_aligned_independent_targets(tmp_path, capsys):
    np = pytest.importorskip("numpy")
    ids, genes = np.array(["a", "b", "c"]), np.array(["g1", "g2", "g3"])
    donors = np.array(["first", "second", "third"])
    delta = np.array([[2., -1., 3.], [1., 3., -2.], [-2., 2., 4.]])
    controls = np.array([[1.], [4.], [10.]]) + np.arange(3)
    paths = {k: tmp_path/(k + ".npz") for k in ("targets", "controls", "reference", "candidate")}
    np.savez(paths["targets"], ids=ids, outputs=genes, groups=["arm"] * 3, donors=donors, values=controls + delta)
    for name, values in (("controls", controls), ("reference", controls + delta),
                         ("candidate", controls + np.roll(delta, 1, axis=0))):
        # A candidate-supplied donor designation cannot relabel the independent observations.
        np.savez(paths[name], ids=ids[::-1], outputs=genes[::-1], donors=np.roll(donors, 1)[::-1],
                 values=values[::-1, ::-1])
    panel = {"genes": list(genes), "min_delta_pearson": .9, "min_direction_agreement": .9, "max_delta_rmse": .05,
             "required_conditions": ["arm"], "donor_gate": {"min_donors": 3, "min_passing_fraction": 1}}
    config = tmp_path/"panel.json"
    config.write_text(json.dumps(panel))
    args = ("response", paths["reference"], paths["candidate"], "--targets", paths["targets"],
            "--controls", paths["controls"], "--panel", config)
    row = command(capsys, *args, code=1)["conditions"]["arm"]
    assert row["baseline"]["donor_gate"]["passing"] == 3
    assert row["candidate"]["pooled_passed"] and row["candidate"]["donor_gate"]["passing"] == 0
    np.savez(paths["targets"], ids=ids, outputs=genes, groups=["arm"] * 3, values=controls + delta)
    assert "donors" in command(capsys, *args, code=2)["detail"]
