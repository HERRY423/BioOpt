"""Independent donor bounds, cluster diagnostics and transferable deployment evidence."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from conftest import ROOT
from bioopt.cli import main as bioopt

SCRIPTS = Path(ROOT) / "skills/auto-optimize/scripts"
sys.path.insert(0, str(SCRIPTS))
import autoopt
import autoopt_control as control
import autoopt_equivalence as equivalence


def test_exact_donor_bound_handles_small_cohorts_and_ties():
    np = pytest.importorskip("numpy")
    binom = pytest.importorskip("scipy.stats").binom
    from bioopt_model.response import ResponseEvaluation, donor_lower_bound, validate_panel

    for n in (4, 8, 20):
        for probability in (.05, .4, .8, .99):
            bad = sum(binom.pmf(k, n, probability) for k in range(n + 1)
                      if donor_lower_bound(k, n, .025) > probability)
            assert bad <= .025 + 1e-12
    assert donor_lower_bound(0, 4, .025) == 0
    assert donor_lower_bound(4, 4, .025) == pytest.approx(.025**.25)
    panel = {"genes": ["a", "b", "c"], "min_delta_pearson": .95, "min_direction_agreement": 1, "max_delta_rmse": 0,
             "required_conditions": ["a", "b"], "donor_gate": {"min_donors": 4, "min_passing_fraction": .8, "confidence": .95}}
    validate_panel(panel)
    donors = ["d1"] * 4 + ["d2", "d3", "d4"]
    cond = ["a"] * len(donors) + ["b"] * len(donors)
    truth = np.tile([3., -2., 1.], (len(cond), 1))
    ctrl = np.zeros_like(truth)
    args = (cond, truth, ctrl, panel, donors * 2)
    row = ResponseEvaluation(*args).assess(truth)["conditions"]["b"]
    result = row["donor_gate"]
    assert row["pooled_passed"] and not row["passed"]
    assert result["passing"] == 4 and result["lower_bound"] == pytest.approx(.0125 ** .25)
    assert not result["sufficient_design"] and result["family_size"] == 4
    with pytest.raises(ValueError, match="even 4/4"):
        ResponseEvaluation(*args, require_attainable=True)
    with pytest.raises(ValueError, match="exactly"):
        ResponseEvaluation(cond, truth, ctrl, {**panel, "required_conditions": ["a"]}, donors * 2)
    with pytest.raises(ValueError, match="below 1"):
        validate_panel({**panel, "donor_gate": {**panel["donor_gate"], "min_passing_fraction": 1}})
    supported = [str(i) for i in range(23)]
    larger_truth = np.tile([3., -2., 1.], (46, 1))
    fit = ResponseEvaluation(["a"] * 23 + ["b"] * 23, larger_truth, np.zeros_like(larger_truth), panel,
                             supported * 2, require_attainable=True)
    assert fit.assess(larger_truth)["passed"]
    wrong = larger_truth.copy()
    wrong[:6] *= -1
    assert not fit.assess(wrong)["conditions"]["a"]["donor_gate"]["passed"]


def test_cluster_audit_agrees_with_exact_silhouette(tmp_path, capsys):
    np = pytest.importorskip("numpy")
    metrics = pytest.importorskip("sklearn.metrics")
    from bioopt import cluster_audit

    ids = np.array([f"c{i:02}" for i in range(12)])
    truth = np.repeat(["type-a", "type-b", "type-c"], [6, 4, 2])
    observed = np.array([0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 2])
    pts = np.arange(24, dtype=float).reshape(-1, 2)
    pts[0] = pts[1]
    a, b, meta, cfg = [tmp_path/name for name in ("a.npz", "b.npz", "meta.npz", "cfg.json")]
    np.savez(meta, ids=ids, labels=truth, batches=np.resize(["x", "y"], len(ids)), embedding=pts)
    np.savez(a, ids=ids, labels=truth)
    np.savez(b, ids=ids[::-1], labels=observed[::-1])
    design = {"metadata": "meta.npz", "labels": ["type-c"], "silhouette": {"max_sites_per_label": 20, "seed": 43}}
    cfg.write_text(json.dumps(design))
    assert bioopt(["audit", "clusters", str(a), str(b), "--config", str(cfg)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "evaluated"
    assert report["partition_agreement"]["ari"] == pytest.approx(metrics.adjusted_rand_score(truth, observed))
    assert report["labels"]["type-c"]["batch_support"] == {"x": 1, "y": 1}
    best = report["labels"]["type-c"]["candidate"]
    assert (best["tp"], best["fp"], best["fn"]) == (1, 0, 1) and best["f1"] == pytest.approx(2/3)
    oracle = metrics.silhouette_samples(pts, observed)
    candidate = report["silhouette"]["candidate"]
    assert candidate["weighted_mean"] == pytest.approx(oracle.mean())
    assert candidate["by_label"]["type-c"]["mean"] == pytest.approx(oracle[-2:].mean())
    design["silhouette"]["max_sites_per_label"] = 2
    cfg.write_text(json.dumps(design))
    sampled = cluster_audit.compare(a, b, cfg)["silhouette"]
    with np.load(meta) as z:
        reversed_meta = {name: z[name][::-1] for name in z}
    np.savez(meta, **reversed_meta)
    assert cluster_audit.compare(a, b, cfg)["silhouette"] == sampled
    assert sampled["candidate"]["weighted_mean"] == pytest.approx(sum(
        d["mean"]*d["cells"]/len(ids) for d in sampled["candidate"]["by_label"].values()))
    for labels in (np.zeros(len(ids)), np.arange(len(ids))):
        np.savez(b, ids=ids, labels=labels.astype(int))
        assert not cluster_audit.compare(a, b, cfg)["silhouette"]["candidate"]["defined"]
    np.savez(b, ids=ids[:-1], labels=observed[:-1])
    with pytest.raises(ValueError, match="IDs differ"):
        cluster_audit.compare(a, b, cfg)
    with pytest.raises(ValueError, match="independent"):
        cluster_audit.compare(a, meta, cfg)


def test_export_and_replay_only_registered_snapshots(tmp_path, monkeypatch, capsys):
    def git(tree, *args):
        return subprocess.check_output(["git", "-C", str(tree), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgSign=false", *args]).decode().strip()

    src, frozen, run = (tmp_path / name for name in ("src", "workload", "run"))
    for path in (src, frozen): path.mkdir()
    git(src, "init", "-q")
    private = src / "prior.txt"
    private.write_bytes(b"irrelevant ancestral blob")
    git(src, "add", ".")
    git(src, "commit", "-qm", "earlier revision")
    old = git(src, "rev-parse", "HEAD:prior.txt")
    private.unlink()
    code = src / "cost"
    code.write_bytes(b"100")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "baseline")
    cfg = frozen/"config.json"
    driver = frozen/"gate.py"
    driver.write_bytes(b"import sys\nfrom pathlib import Path\nsys.exit(int(Path('cost').read_text()) < 1)\n")
    if os.name != "nt":
        driver.chmod(0o755)
    spec = {"metric": "cost", "seeds": [1, 2, 3], "confirmation_seeds": list(range(10, 16)), "files": ["gate.py"],
            "gate": ["{python}", "{spec}/gate.py"],
            "benchmark": ["{python}", "-c", "import json;print(json.dumps({'cost':int(open('cost').read())}))"],
            "equivalence": {"mode": "tolerant", "targets": ["lab"]}}
    cfg.write_text(json.dumps(spec))
    def command(*args):
        monkeypatch.setattr(sys, "argv", ["autoopt", *map(str, args)])
        autoopt.main()
        return json.loads(capsys.readouterr().out)
    def local(*args):
        return command("--run", run, *args)
    monkeypatch.setattr(equivalence, "machine", lambda _: "a" * 64)
    local("init", "--source", src, "--config", cfg)
    local("baseline")
    active = local("start", "--idea", "reduce cost")["active"]["id"]
    (run/active/"cost").write_text("80")
    git(run/active, "commit", "-qam", "candidate")
    local("score")
    state = local("finish")
    assert control.performance_confirmed(state) and not control.delivery_confirmed(state)
    packaged, detached = tmp_path/"package", tmp_path/"detached"
    local("export-verification", "--out", packaged, "--include-inputs")
    local("export-verification", "--out", detached)
    assert not (detached/"workload").exists()
    assert str(tmp_path) not in (detached/"request.json").read_text()
    if os.name != "nt":
        assert os.access(packaged/"workload/gate.py", os.X_OK)
    def replay(pkg, output, *args):
        return command("verify-package", "--package", pkg, "--out", tmp_path/output, "--target", "lab", *args)
    with pytest.raises(ValueError, match="provide --config"):
        replay(detached, "missing-inputs")
    with pytest.raises(autoopt.RunError, match="different deployment machine"):
        replay(packaged, "same-host")
    assert not (tmp_path/"same-host").exists()
    monkeypatch.setattr(equivalence, "machine", lambda _: "b" * 64)
    ok = replay(detached, "receipt", "--config", cfg)
    assert ok["revisions"]["candidate"]["commit"] == state["trials"][-1]["commit"]
    log = tmp_path/"receipt/candidate/gate/10.stdout.log"
    raw = log.read_bytes()
    log.write_bytes(raw + b"changed")
    with pytest.raises(ValueError, match="changed verification log"):
        local("accept-verification", "--receipt", tmp_path/"receipt/verification.json", "--logs", tmp_path/"receipt")
    log.write_bytes(raw)
    for mutation in ("omit", "repeat", "failed", "legacy"):
        broken = json.loads(json.dumps(ok))
        rows = broken["revisions"]["candidate"]["check_runs"]["gate"]
        if mutation == "omit":
            rows.pop()
        elif mutation == "repeat":
            rows.append(rows[0])
        elif mutation == "failed":
            rows[0]["status"] = "failed"
        else:
            broken.pop("verification_schema")
        assert not equivalence.valid_receipt(state, "lab", broken)
    historical = dict(state)
    historical.pop("verification_schema")
    old_receipt = json.loads(json.dumps(ok))
    old_receipt.pop("verification_schema")
    for revision in old_receipt["revisions"].values():
        revision.pop("check_runs")
    assert equivalence.valid_receipt(historical, "lab", old_receipt)
    assert not equivalence.valid_receipt(state, "lab", old_receipt)
    assert control.delivery_confirmed(local("accept-verification", "--receipt", tmp_path/"receipt/verification.json",
                                          "--logs", tmp_path/"receipt"))
    # Inspect the exported object store. Even a reachable ancestor's unrelated blob stays local.
    bare = tmp_path/"inspect"
    git(tmp_path, "init", "--bare", str(bare))
    with (packaged/"revisions.pack").open("rb") as f:
        subprocess.run(["git", "-C", str(bare), "index-pack", "--stdin"], stdin=f, check=True, capture_output=True)
    assert subprocess.run(["git", "-C", str(bare), "cat-file", "-e", old], capture_output=True).returncode
    (packaged/"workload/gate.py").write_text("pass")
    with pytest.raises(autoopt.RunError, match="same frozen contract"):
        replay(packaged, "changed-data")
    (detached/"revisions.pack").write_bytes(b"truncated")
    with pytest.raises(ValueError, match="SHA-256"):
        replay(detached, "changed-pack", "--config", cfg)
    assert not (tmp_path/"changed-pack").exists()
