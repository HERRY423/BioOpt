"""Contracts for the staged computational-biology roadmap."""

import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path
import platform

import pytest

from conftest import ROOT
sys.path.insert(0, str(Path(ROOT) / "skills/auto-optimize/scripts"))
import autoopt
import autoopt_control as control
import autoopt_equivalence as equivalence
import autoopt_ship


def test_search_and_confirmation_error_budgets():
    state = {"trials": [{}] * 20, "settings": {"confirmation_alpha": .05}}
    design = control.statistical_summary(state)
    assert design["hypothetical_independent_uncorrected_fwer"] == pytest.approx(1 - .95**20)
    assert design["reserved_confirmations"] == 0
    state["confirmation"] = {"status": "complete"}
    assert control.statistical_summary(state)["allocated_fwer_upper_bound"] == .05
    state["finish_history"] = [{"confirmation": {"status": "complete"}}]
    assert control.statistical_summary(state)["reserved_confirmations"] == 1
    state["finish_history"] = [{"paired": {"confirmed": True}}]
    assert control.statistical_summary(state)["allocated_fwer_upper_bound"] is None


@pytest.mark.parametrize("mode", ["exact", "heldout-byte-fault", "tolerant"])
def test_delivery_modes_from_cli(tmp_path, monkeypatch, capsys, mode):
    root, freeze = tmp_path / "run", tmp_path / "contract"
    freeze.mkdir()
    cost, output = tmp_path / "cost.txt", tmp_path / "output.bin"
    cost.write_text("100")
    output.write_bytes(b"123\x00")
    raw = ["{python}", "-c", "import sys; sys.stdout.buffer.write(open('output.bin','rb').read())"]
    rule = {"mode": "tolerant", "targets": ["lab"]} if mode == "tolerant" else {"mode": "exact", "outputs": {"matrix": raw}}
    if mode == "tolerant":
        rule["target_platforms"] = {"lab": {"platform": sys.platform, "architecture": platform.machine()}}
    spec = {"metric": "cost", "seeds": [1, 2, 3], "confirmation_seeds": list(range(10, 16)), "files": [],
            "gate": ["{python}", "-c", "pass"], "equivalence": rule,
            "benchmark": ["{python}", "-c", "import json; print(json.dumps({'cost':int(open('cost.txt').read())}))"]}
    if mode == "heldout-byte-fault":
        spec["heldout"] = spec["benchmark"]
        rule["heldout_outputs"] = {"distinct_input": ["{python}", "-c", "print(open('cost.txt').read())"]}
    config = freeze / "config.json"
    config.write_text(json.dumps(spec))
    if mode == "tolerant":
        monkeypatch.setattr(equivalence, "machine", lambda _: "a" * 64)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["autoopt", "--run", str(root), *map(str, args)])
        autoopt.main()
        return json.loads(capsys.readouterr().out)

    def score(value):
        active = run("start", "--idea", "smaller cost")["active"]["id"]
        tree = root / active
        (tree / cost.name).write_text("80")
        (tree / output.name).write_bytes(value)
        subprocess.run(["git", "-C", str(tree), "-c", "user.name=Tester", "-c", "user.email=t@example.org",
                        "-c", "commit.gpgSign=false", "commit", "-qam", "candidate"], check=True)
        return active, run("score")["trials"][-1]
    run("init", "--file", cost, "--file", output, "--config", config)
    run("baseline")
    if mode == "exact":
        _, bad = score(b"123\x01")
        assert not bad["kept"] and "Byte-exact" in bad["error"]
    active, trial = score(output.read_bytes())
    assert trial["kept"]
    final = run("finish")
    if mode == "heldout-byte-fault":
        assert final["paired"]["confirmed"] and "distinct_input" in final["heldout"]["error"]
        assert final["confirmation"]["status"] == "different" and not control.delivery_confirmed(final)
        assert (root / "candidate.patch").is_file() and not (root / "winner.patch").exists()
        return
    assert control.performance_confirmed(final)
    assert not control.performance_confirmed({**final, "confirmation": None})
    assert final["confirmation"]["design"]["confirmation_test"] == final["settings"]["confirmation_test"] == "paired_minimum"
    assert final["paired"]["minimum_effect"]["pairs_above_minimum"] == len(spec["confirmation_seeds"])
    design = {**final["confirmation"]["design"], "confirmation_test": "changed"}
    assert not control.performance_confirmed({**final, "confirmation": {**final["confirmation"], "design": design}})
    if mode == "exact":
        assert control.delivery_confirmed(final)
        assert set(json.loads((root / "logs/paired/winner/exact-outputs.json").read_bytes())["matrix"]) == {str(s) for s in spec["confirmation_seeds"]}
        return
    assert not control.delivery_confirmed(final) and (root / "candidate.patch").is_file()
    with pytest.raises(autoopt_ship.DeliveryError, match="confirmed"):
        run("ship", "--mode", "patch")
    out = tmp_path / "deployment"
    verify = ("verify-deployment", "--target", "lab", "--config", config, "--baseline-tree", root / "A0",
              "--candidate-tree", root / active, "--out", out)
    with pytest.raises(autoopt.RunError, match="different deployment machine"):
        run(*verify)
    monkeypatch.setattr(equivalence, "machine", lambda _: "b" * 64)
    with monkeypatch.context() as patch:
        patch.setattr(control, "hardware", lambda *_: {"platform": "wrong", "architecture": platform.machine()})
        with pytest.raises(autoopt.RunError, match="differs from the frozen target"):
            run(*verify)
    receipt = run(*verify)
    assert receipt["revisions"]["candidate"]["commit"] == trial["commit"]
    for key, value in (("target", "unknown"), ("verification_id", "old"), ("contract_sha256", "wrong"),
                       ("host_sha256", "a" * 64), ("environment", {}),
                       ("environment", {"platform": sys.platform, "architecture": "wrong"}), ("check_seeds", {}), ("status", "different"), ("revisions", {})):
        path = tmp_path / "invalid.json"
        path.write_text(json.dumps({**receipt, key: value}))
        with pytest.raises(autoopt.RunError, match="does not verify"):
            run("accept-verification", "--receipt", path)
    monkeypatch.setattr(equivalence, "machine", lambda _: "a" * 64)
    accepted = run("accept-verification", "--receipt", out / "verification.json")
    assert control.delivery_confirmed(accepted) and (root / "winner.patch").is_file()
    assert not (root / "candidate.patch").exists()
    assert run("ship", "--mode", "patch")["confirmed"]
    log = run("review-log")
    assert log["decisions"][0]["decision"] == "retained" and not log["pending_targets"]
    assert str(tmp_path) not in json.dumps(log) and "smaller cost" not in json.dumps(log)
    draft = run("ship", "--mode", "issue", "--compact-disclosure")
    assert "BioOpt" in str(draft) and "Automated search and verification" not in str(draft)
    assert run("accept-verification", "--receipt", out / "verification.json")["deployments"] == accepted["deployments"]
    reopened = run("reopen", "--reason", "inspect another candidate")
    assert "lab" in reopened["finish_history"][0]["deployments"] and not reopened.get("deployments")


def test_local_moran_weighted_oracle_and_fixed_sample(tmp_path):
    np = pytest.importorskip("numpy")
    from bioopt import stochastic
    ids = np.array(list("abcdef"))
    edges = np.array([[0, 1], [1, 2], [2, 3], [3, 4]])
    w = np.array([2., 1., 3., 4.])
    signal = np.array([0., 3., -1., .5, 2., 4.])
    graph = (*edges.T, w)
    z = signal - signal.mean()
    W = np.zeros((len(ids), len(ids)))
    W[tuple(edges.T)] = W[tuple(edges.T[::-1])] = w
    expected = z[:5] * (W @ z)[:5] / W.sum(axis=1)[:5] / np.mean(z**2)
    full = stochastic.LocalMoran(ids, graph, {})
    assert full.values(signal) == pytest.approx(expected)
    assert full.coverage["isolates"] == 1
    order = np.array([5, 2, 0, 4, 1, 3])
    path = tmp_path / "graph.npz"
    np.savez(path, ids=ids[order], edges=np.argsort(order)[edges[::-1]], weights=w[::-1])
    for cap in (1, 3, 5, 100):
        rule = {"max_sites": cap, "sample_seed": 1701}
        sample = stochastic.LocalMoran(ids, graph, rule)
        repeat = stochastic.LocalMoran(*stochastic.read_graph(path), rule)
        assert sample.coverage == repeat.coverage
        assert repeat.values(signal) == pytest.approx(expected[sample.sites])
        assert sample.coverage["sampled"] == (cap < 5)
    with pytest.raises(ValueError, match="constant"):
        full.values(np.ones(len(ids)))


def test_edge_suite_public_cli(tmp_path, capsys):
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    from bioopt.cli import main
    suite, measured = tmp_path / "frozen", tmp_path / "candidate"
    assert main(["fixture", "edge-suite", "--dir", str(suite)]) == 0
    capsys.readouterr()
    shutil.copytree(suite / "reference", measured)
    assert main(["gate", "edge-suite", str(suite), str(measured)]) == 0
    capsys.readouterr()
    assert main(["gate", "edge-suite", str(suite), str(suite / "planted-faults")]) == 1
    fault = json.loads(capsys.readouterr().out)["cases"]
    assert all(v["status"] == "different" for v in fault.values())
    assert fault["clustering"]["all_cells"]["status"] == "pass"
    assert fault["clustering"]["minority_neighbours"]["metrics"]["ari"]["bound"] == 0
    assert fault["spatial"]["metrics"]["moran"]["passed"] and not fault["spatial"]["metrics"]["local_moran"]["passed"]
    assert fault["response"]["conditions"]["small"]["candidate"]["delta_pearson"] is None
    (measured / "predictions.npz").unlink()
    assert main(["gate", "edge-suite", str(suite), str(measured), "--case", "population"]) == 0
    assert main(["gate", "edge-suite", str(suite), str(measured)]) == 2


def test_perturbation_selection_and_one_shot_failure(tmp_path):
    np = pytest.importorskip("numpy")
    pytest.importorskip("torch")
    from bioopt_model import data, network, study
    genes = ["g1", "g2", "g3"]
    source, split = tmp_path / "input.tsv", tmp_path / "split"
    controls = ["c1", "c2", "c3"]
    with source.open("w", newline="") as stream:
        w = csv.writer(stream, delimiter="\t")
        w.writerow(["id", "donor", "dose", "arm", *genes, *controls])
        for donor in range(14):
            for k, dose in enumerate([-.8, -.35, .35, .8]):
                y = np.array([2 * dose, -dose, dose * .5])
                delta = np.array([1., -.8, .2]) * (1 if k % 2 else -1)
                # The sealed donors have matched controls on the prediction scale but a reversed response.
                if donor >= 10:
                    target, ctrl = y - 2 * delta, y - delta
                else:
                    target, ctrl = y, y - delta
                w.writerow([f"{donor}-{k}", f"d{donor}", dose, f"a{k % 2}", *target, *ctrl])
    manifest = data.split(source, split, "id", "donor", 29, [f"d{i}" for i in range(6, 10)], [f"d{i}" for i in range(10, 14)])
    response = {"condition": "arm", "controls": dict(zip(genes, controls)), "panel": {
        "genes": genes, "min_delta_pearson": .9, "min_delta_spearman": .9, "min_direction_agreement": 1., "max_delta_rmse": .15}}
    spec = {"task": "perturbation", "target": genes, "features": ["dose"], "response": response,
            "epochs": 130, "patience": 10, "seeds": [7], "candidates": [{"name": "mlp", "hidden": [12], "lr": .03}],
            "inference": {"batch_sizes": [8], "warmup": 1, "repeats": 2}}
    for invalid in ({k: v for k, v in spec.items() if k != "response"},
                    {**spec, "response": {**response, "panel": {k: v for k, v in response["panel"].items() if k != "min_delta_spearman"}}},
                    {**spec, "baseline_min_gain": 0}, {**spec, "response": {**response, "condition": "id"}}):
        with pytest.raises(ValueError):
            network.settings(invalid, manifest)
    cfg, run = tmp_path / "config.json", tmp_path / "model"
    cfg.write_text(json.dumps(spec))
    test = split / "test.tsv"
    parked = tmp_path / "parked"
    test.rename(parked)
    try:
        result = study.search(split, cfg, run)
    finally:
        parked.rename(test)
    assert result["selection_metric"] == "condition_mean_delta_pearson"
    frozen = json.loads((run / "study.json").read_bytes())
    assert frozen["validation_response"]["passed"] and frozen["profiles"][0]["response"]["passed"]
    assert not (split / "test-receipt.sqlite3").exists()
    sealed = study.finalize(run)
    assert sealed["status"] == "different" and sealed["gate"]["response_failed"]
    assert "Matched-control response failed" in sealed["gate"]["reason"]
    assert all(not r["passed"] for r in sealed["response"]["selected"]["conditions"].values())
    assert "Delta Spearman" in (run / "report.md").read_text(encoding="utf-8")
    assert study.finalize(run) == sealed


def test_stratified_response_rank_and_both_simple_baselines():
    np = pytest.importorskip("numpy")
    from bioopt_model.response import StudyResponse, average_ranks
    genes = ["x", "y", "z"]
    panel = {"genes": genes, "min_delta_pearson": .7, "max_delta_rmse": 1., "min_direction_agreement": 1., "min_delta_spearman": .7}
    rule = {"condition": "arm", "controls": {g: "ctrl_" + g for g in genes}, "panel": panel, "min_delta_gain": .01}
    rows = [{"arm": "A", **{"ctrl_" + g: 10 for g in genes}}] * 4
    truth = np.array([[9, 11, 12]] * 3 + [[9, 12, 11]], dtype=float)
    assert average_ranks(np.array([3, 1, 1, 2])).tolist() == [4, 1.5, 1.5, 3]
    simple = np.array([[8, 8, 12]] * 4)
    def evaluate(linear):
        return StudyResponse(rows, truth, {"target": genes, "response": rule},
                             {"mean": simple, "linear": linear}, ["d1"] * 3 + ["d2"]).assess(truth)
    passed = evaluate(simple)["conditions"]["A"]
    assert passed["passed"] and passed["groups"] == 2 and passed["samples"] == 4
    assert passed["delta_spearman"] == pytest.approx(1.)
    tied = evaluate(truth)["conditions"]["A"]
    assert not tied["passed"] and tied["baseline_comparisons"]["linear"]["gain"] == 0
    assert evaluate(np.full_like(truth, 10.))["conditions"]["A"]["baseline_comparisons"]["linear"]["gain"] is None


def test_constant_background_gene_remains_in_perturbation_rmse():
    np = pytest.importorskip("numpy")
    from bioopt_model.metrics import gate
    truth = np.array([[1., 8.], [2., 8.], [3., 8.]])
    actual = truth.copy()
    actual[:, 1] += 1.
    receipt = gate(truth, actual, "pearson", .1, truth, allow_constant_targets=True)
    assert receipt["candidate"] == [1., None]
    assert receipt["quality_checks"]["rmse"]["candidate"] == [0., 1.] and not receipt["passed"]


@pytest.mark.parametrize("unit", ["sample", "group"])
def test_train_only_baselines_and_matched_responses_on_heldout_donors(tmp_path, unit):
    np = pytest.importorskip("numpy")
    pytest.importorskip("torch")
    from bioopt_model import data, study
    source, split, run = tmp_path / "quadratic.tsv", tmp_path / "split", tmp_path / "model"
    genes = ["g1", "g2", "g3"]
    controls = ["c1", "c2", "c3"]
    with source.open("w", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(["id", "donor", "x", "arm", *genes, *controls])
        for donor in range(12):
            for k, x in enumerate([-2., -1., 1., 2.]):
                y = (x**2 - 2.5) * np.array([1., -.3, -.7]) + .25 * np.array([.4, -1.7, 1.3])
                writer.writerow([f"{donor}-{k}", f"d{donor}", x, str(abs(x)), *y, 0., 0., 0.])
    data.split(source, split, "id", "donor", 87, ["d6", "d7", "d8"], ["d9", "d10", "d11"])
    config = tmp_path / "study-config.json"
    config.write_text(json.dumps({"task": "perturbation", "target": genes, "unit": unit, "bootstrap_repeats": 16, "features": ["x"],
        "baseline_min_gain": .05, "response": {"condition": "arm", "controls": dict(zip(genes, controls)),
            "min_delta_gain": .1, "panel": {"genes": genes, "min_delta_pearson": .90, "min_delta_spearman": .9,
                                             "max_delta_rmse": .2, "min_direction_agreement": 1.,
                                             "required_conditions": ["1.0", "2.0"],
                                             "donor_gate": {"min_donors": 3, "min_passing_fraction": 1.}}},
        "epochs": 150, "patience": 20, "seeds": [7, 11], "candidates": [{"name": "quadratic-mlp", "hidden": [12], "lr": .025,
                                                                          "batch_size": 12}],
        "inference": {"batch_sizes": [8], "precisions": ["fp32", "bf16"], "max_drop": .02,
                      "quality_limits": {"rmse": .02}, "warmup": 1, "repeats": 2}}))
    selected = study.search(split, config, run)
    assert all("response" in p for p in selected["profiles"])
    final = study.finalize(run)
    assert final["status"] == "pass" and final["simple_baselines"]["passed"] and final["reference_simple_baselines"]["passed"]
    assert all(ci["defined"] == 16 for ci in final["uncertainty_by_output"].values())
    for side in ("reference", "selected"):
        for row in final["response"][side]["conditions"].values():
            assert row["donor_gate"]["passing"] == row["donor_gate"]["count"] == 3
            for donor in row["donor_gate"]["donors"].values():
                assert set(donor["baseline_comparisons"]) == {"mean", "linear"}
            assert set(row["baseline_comparisons"]) == {"mean", "linear"}
            assert all(b["gain"] >= .1 for b in row["baseline_comparisons"].values())


def test_minimum_effect_requires_evidence_at_the_declared_floor():
    spec = {"direction": "min", "metric": "cost", "observe": [], "min_gain_pct": 5, "confirmation_basis": "objective"}
    rows = [{"seed": s, "baseline": 100, "winner": 100 - g} for s, g in enumerate([1]*4 + [6]*6)]
    old = control.assess(rows, spec)
    assert old["confirmed"] and old["p_value"] == 2/1024
    fixed = {**spec, "confirmation_test": "paired_minimum"}
    receipt = control.assess(rows, fixed)
    assert not receipt["confirmed"] and receipt["p_value"] == 386/1024
    assert receipt["zero_gain_p_value"] == old["p_value"]
    effect = receipt["minimum_effect"]
    assert (effect["pairs_above_minimum"], effect["median_excess"], effect["lower_excess_bound"]) == (6, 1, -4)
    assert control.assess(rows * 3, fixed)["p_value"] == receipt["p_value"]
    assert control.assess([{**r, "winner": 95} for r in rows], fixed)["p_value"] == 1.
    for direction, winner in (("min", -110), ("max", -90)):
        good = control.assess([{**r, "baseline": -100, "winner": winner} for r in rows], {**fixed, "direction": direction})
        assert good["confirmed"] and good["minimum_effect"]["lower_excess_bound"] == 5.
    # The floor comes from each timed pair, before collapsing repeated runs of a seed.
    uneven = [{"seed": 4, "baseline": a, "winner": b} for a, b in [(0, -1), (100, 90), (2000, 1990)]]
    measured = control.assess(uneven, fixed)
    assert measured["minimum_effect"]["by_seed"] == [{"seed": 4, "measurements": 3, "excess": 1}]
    assert measured["minimum_effect"]["lower_excess_bound"] is None


def test_minimum_effect_bound_and_type_one_under_exact_null():
    from math import comb
    for n in range(2, 17):
        for alpha in (.01, .05, .125):
            rejected = 0
            for wins in range(n + 1):
                blocks = {i: [{"baseline": 100, "winner": 94 if i < wins else 96}] for i in range(n)}
                effect = control.minimum_effect(blocks, 1, 5, alpha)
                bound = effect["lower_excess_bound"]
                reject = effect["p_value"] <= alpha
                assert reject == (bound is not None and bound > 0)
                rejected += comb(n, wins) * reject
            assert rejected / (2**n) <= alpha


def test_donor_units_fail_closed_with_replicates_and_flat_observations():
    np = pytest.importorskip("numpy")
    from bioopt_model.response import ResponseEvaluation, validate_panel

    panel = {"genes": ["a","b","c"], "min_delta_pearson": .98, "min_direction_agreement": 1,
             "max_delta_rmse": .01, "required_conditions": ["treated"],
             "donor_gate": {"min_donors": 3, "min_passing_fraction": .7}}
    truth = np.array([[2, -1, 4]] * 8 + [[5, 2, -3], [0, 0, 0]], dtype=float)
    conditions = ["treated"] * 10
    donors = ["d1"] * 8 + ["d2", "d3"]
    for equal in (False, True):
        evaluation = ResponseEvaluation(conditions, truth, np.zeros_like(truth), panel, donors, equal_donors=equal)
        row = evaluation.assess(truth)["conditions"]["treated"]
        assert row["pooled_passed"] and not row["passed"]
        gate = row["donor_gate"]
        assert gate["passing_fraction"] == 2/3 and gate["donors"]["d1"]["samples"] == 8
        assert gate["donors"]["d3"]["delta_pearson"] is None
        assert gate["donors"]["d3"]["direction_agreement"] is None
        assert json.dumps(row, allow_nan=False)
        base = truth.copy()
        base[:8] *= -1
        # One donor's candidate and baseline are identical: a strict zero margin still fails there.
        compared = evaluation.assess(truth, {"linear": evaluation.scores(base)}, 0)["conditions"]["treated"]
        assert compared["donor_gate"]["donors"]["d2"]["baseline_comparisons"]["linear"]["gain"] == 0
    for identities in (None, ["d1"] * 10, ["d1"] * 9 + [""], list(range(10))):
        with pytest.raises(ValueError, match="donor"):
            ResponseEvaluation(conditions, truth, truth, panel, identities)
    with pytest.raises(ValueError, match="missing required"):
        ResponseEvaluation(["missing"] * 10, truth, truth, panel, donors)
    for invalid in ({"min_donors": 1, "min_passing_fraction": 1}, {"min_donors": 2, "min_passing_fraction": 0}):
        with pytest.raises(ValueError):
            validate_panel({**panel, "donor_gate": invalid})
