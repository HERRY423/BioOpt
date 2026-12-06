"""Regressions from the technical review of 74ece6f."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from conftest import ROOT

sys.path.insert(0, str(Path(ROOT)/"skills/auto-optimize/scripts"))
import autoopt
import autoopt_control as control
import autoopt_files
import autoopt_report
import autoopt_ship
from auto_optimize import cli as installer
from bioopt import table, variants
from bioopt.common import Difference


def test_sign_test_blocks_noisy_and_pseudoreplicated_delivery(tmp_path):
    settings = {"direction":"min","metric":"time","min_gain_pct":0,"observe":[]}
    def record(seeds, winners):
        rows = [{"seed": s, "baseline": 100, "winner": w} for s,w in zip(seeds, winners)]
        return {"runs": rows, "confirmed": True}
    noise = record(range(6), [80,80,80,80,101,101])
    result = control.reviewed_record(noise, settings)
    assert result["p_value"] == 0.6875 and not result["confirmed"]
    pseudo = record([1,2,3]*2, [80]*6)
    result = control.reviewed_record(pseudo, settings)
    assert result["independent_seeds"] == 3 and result["p_value"] == 0.25 and not result["confirmed"]
    good = record(range(6), [80]*6)
    assert not control.reviewed_record(good, settings)["confirmed"]
    assert not control.reviewed_record({**good, "method": "sign test"}, settings)["confirmed"]
    settings["confirmation_seeds"] = list(range(6))
    state = {"settings":settings,"paired": good,"finished":True,"winner":"A1",
             "baseline":{"id":"A0","values":[100]},"trials":[{"id":"A1","parent":"A0","kept":True,"values":[80]}]}
    assert autoopt_ship.paired_confirmed(state)
    assert not control.reviewed_record(record(range(1,7), [80]*6), settings)["confirmed"]
    assert not control.reviewed_record(record(range(6), [float("nan")]+[80]*5), settings)["confirmed"]
    assert not autoopt_ship.paired_confirmed({**state, "settings": {**settings, "heldout_required": True}})
    state["heldout"] = noise
    assert not autoopt_ship.paired_confirmed(state)
    a = autoopt_report.dashboard_data(tmp_path, state, embed_diffs=False)
    assert a["paired"]["confirmed"] and not a["heldout"]["confirmed"]
    report, _ = autoopt_report.write_final(tmp_path, state, "zh")
    assert "留出数据" in report.read_text(encoding="utf-8") and "未通过" in report.read_text(encoding="utf-8")
    seeds = control.confirmation_seeds({"seeds":[1,2,3]})
    assert len(set(seeds)) == 6 and not set(seeds) & {1,2,3}
    assert control.sign_test(0,0) == 1


def test_frozen_hash_finds_same_size_edit_with_restored_mtime(tmp_path, monkeypatch):
    file = tmp_path/"frozen.bin"
    file.write_bytes(b"abcd")
    count = []
    original = autoopt_files.stream_hash
    def counted(f):
        count.append(1)
        return original(f)
    monkeypatch.setattr(autoopt_files, "stream_hash", counted)
    cache = {}
    times = file.stat()
    first = autoopt.digest(file, cache)
    reads = 2 if os.name == "nt" else 1
    assert autoopt.digest(file, cache) == first and len(count) == reads
    file.write_bytes(b"abce")
    os.utime(file, ns=(times.st_atime_ns,times.st_mtime_ns))
    if os.name == "nt":
        # A persisted legacy entry can match all of the new file's stat fields.
        with file.open("rb") as stream:
            cache[str(file)] = [autoopt_files.change_stamp(stream), first]
    assert autoopt.digest(file, cache) == hashlib.sha256(b"abce").hexdigest()
    assert len(count) == reads + 1
    if os.name == "nt":
        assert str(file) not in cache


def test_retry_windows_replace_keeps_complete_state(tmp_path, monkeypatch):
    target = tmp_path/"state.json"
    target.write_bytes(b"old")
    original = Path.replace
    attempts = []
    def sharing_violation(path, dest):
        attempts.append(1)
        if len(attempts) <= 2:
            assert dest.read_bytes() == b"old"
            exc = PermissionError("sharing violation")
            exc.winerror = 32
            raise exc
        return original(path, dest)
    monkeypatch.setattr(Path, "replace", sharing_violation)
    autoopt_files.atomic_write(target, b"complete")
    assert len(attempts) == 3 and target.read_bytes() == b"complete" and list(tmp_path.iterdir()) == [target]


def test_gate_timeout_cleans_descendants_even_without_resource_metrics(tmp_path):
    import time
    marker = tmp_path/"late"
    child = f"import time,pathlib;time.sleep(0.7);pathlib.Path({str(marker)!r}).touch()"
    code = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',sys.argv[1]]);time.sleep(5)"
    cfg = {"gate":["{python}","-c",code,child],"timeout_seconds":0.25}
    with pytest.raises(autoopt.RunError, match="timeout"):
        autoopt.invoke("gate",tmp_path/"spec",cfg,tmp_path,1,tmp_path/"log")
    time.sleep(0.8)
    assert not marker.exists()


def test_gpu_decimal_snapshot(monkeypatch):
    monkeypatch.setattr(subprocess,"run",lambda *a,**k:subprocess.CompletedProcess([],0,
                        '0, "GPU, example", 33.4, 12.5, N/A\n',""))
    assert control.gpu_snapshot("nvidia-smi") == [{"index":0,"name":"GPU, example","utilization_pct":33.4,
                                                  "memory_used_mib":12.5,"memory_total_mib":None}]


@pytest.mark.parametrize("client", ["antigravity","codex"])
def test_native_plugin_discovery_and_scoped_uninstall(tmp_path, monkeypatch, client):
    monkeypatch.setenv("HOME",str(tmp_path))
    monkeypatch.setenv("USERPROFILE",str(tmp_path))
    monkeypatch.setenv("CODEX_HOME",str(tmp_path/"codex"))
    monkeypatch.chdir(tmp_path)
    root = (tmp_path/"codex/plugins/cache/bioopt-local/bioopt/test" if client=="codex"
            else tmp_path/".agents/plugins/bioopt")
    manifest = root/("."+client+"-plugin")/"plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name":"bioopt"}')
    skill = root/"skills/auto-optimize"
    skill.mkdir(parents=True)
    (skill/"SKILL.md").write_text("---\nname: auto-optimize\ndescription: test\n---\n")
    assert [e["path"] for e in installer.installations(client=client)] == [str(skill)]
    dest = tmp_path/"standalone"
    assert installer.main(["install","--client",client,"-d",str(dest),"auto-optimize","bio-gates","model-optimize"]) == 0
    assert installer.main(["uninstall","--client",client,"-d",str(dest)]) == 0
    assert sorted(p.name for p in dest.iterdir()) == ["bio-gates","model-optimize"]


def test_scale_and_calibration_regressions():
    np = pytest.importorskip("numpy")
    from bioopt_model.metrics import gate, quality
    y = np.array([-2.,-1.,0.,1.,2.])
    result = gate(y,1000*y+500,"pearson",0.001,y)
    assert not result["passed"] and not result["quality_checks"]["rmse"]["passed"]
    labels, logits = np.array([0,0,1,1]), np.array([-5.,-4.,4.,5.])
    result = gate(logits,logits/100,"auroc",0.001,labels)
    assert not result["passed"] and result["drop"] == [0] and not result["quality_checks"]["brier"]["passed"]
    scores = np.array([100.,-2.,-2.,1.,1.,1.])
    assert quality("auroc",np.repeat([0,1],3),scores,np.repeat(["a","b"],3),"logits") == [1.]


def test_stratification_balances_classes_without_splitting_donors(tmp_path):
    from bioopt_model.data import split
    root=tmp_path/"data.tsv"
    root.write_text("id\tdonor\ty\n"+"".join(f"d{g}-{i}\td{g}\t{int(g<3)}\n" for g in range(12) for i in range(g+2)))
    manifest = split(root,tmp_path/"split","id","donor",7,[],[],stratify="y")
    for f in manifest["folds"].values():
        assert set(f["groups"]) & {"d0","d1","d2"} and set(f["groups"]) - {"d0","d1","d2"}
    root.write_text(root.read_text().replace("\td2\t1","\td2\t0"))
    with pytest.raises(ValueError,match="three"):
        split(root,tmp_path/"bad","id","donor",7,[],[],stratify="y")


def test_streaming_table_effects_and_significant_set(tmp_path):
    ref, actual = tmp_path/"a.tsv", tmp_path/"b.tsv"
    ref.write_text("id\teffect\tfdr\tn\na\t1\t.01\tInf\nb\t3\t.9\tnan\nc\t4\t.009\t-Inf\n")
    actual.write_text("id\teffect\tfdr\tn\nc\t4.1\t.01\t-Infinity\na\t1.1\t.009\t+Inf\nb\t3.1\t.3\tNaN\n")
    spec = dict(keys=["id"], numeric=["effect","fdr","n"], allow_nonfinite=True,
                correlation_column="effect",min_correlation=.999, fdr_column="fdr", min_jaccard=1)
    assert table.compare(ref,actual,**spec)["significant_jaccard"] == 1
    actual.write_text(actual.read_text().replace("3.1\t.3","3.1\t.03"))
    with pytest.raises(Difference,match="Jaccard"):
        table.compare(ref,actual,**spec)


def test_vcf_semantic_keeps_alleles_annotations_and_phasing(tmp_path):
    a,b = tmp_path/"a.vcf",tmp_path/"b.vcf"
    HEAD = "##fileformat=VCFv4.2\n##GATKCommandLine=x\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    a.write_text(HEAD+"1\t1\t.\tG\tA\t30.00\tPASS\t.\tGT:GQ\t0/1:29\n")
    text = HEAD.replace("Line=x","Line=y")+"1\t1\t.\tG\tA\t30\tPASS\t.\tGQ:GT\t29:1/0\n"
    b.write_text(text)
    with pytest.raises(Difference):
        variants.compare(a,b,pre_normalized=True)
    assert variants.compare(a,b,pre_normalized=True,mode="semantic")["records"] == 1
    for faulty in (text.replace('29:1/0','30:1/0'), text.replace('29:1/0','29:1|0')):
        b.write_text(faulty)
        with pytest.raises(Difference):
            variants.compare(a,b,pre_normalized=True,mode="semantic")


def test_wsl_normalizer_preserves_arguments_and_returns_errors(tmp_path, monkeypatch):
    calls = []
    def wsl(argv, **kwargs):
        calls.append(argv)
        if argv[2] == "wslpath":
            return subprocess.CompletedProcess(argv, 0, "/mnt/c/a folder/" + Path(argv[-1]).name + "\n", "")
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    monkeypatch.setattr(subprocess, "run", wsl)
    args = (tmp_path/"calls.vcf", tmp_path/"genome.fa", tmp_path/"output.gz")
    variants.normalize(*args, atomize=True, normalizer="wsl")
    assert calls[-1][:4] == ["wsl.exe", "--exec", "bcftools", "norm"]
    assert calls[-1][-1] == "/mnt/c/a folder/calls.vcf" and "--atomize" in calls[-1] and "-Oz" in calls[-1]
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "missing mount"))
    with pytest.raises(ValueError, match="missing mount"):
        variants.normalize(*args, normalizer="wsl")


def test_anndata_h5ad_zarr_sparse_layout_pca_and_axes(tmp_path):
    ad = pytest.importorskip("anndata")
    pytest.importorskip("zarr")
    np = pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    from scipy import sparse
    from bioopt import anndata_gate
    assert not anndata_gate.typed_equal([1,"a"],["1","a"])
    # Two stored entries at the same coordinate are canonicalized only by the signed contract.
    csr = sparse.csr_matrix((np.array([1.,2.,4.]), np.array([0,0,1]), np.array([0,2,3,3,3])),shape=(4,2))
    src = ad.AnnData(csr)
    src.obs["cluster"] = ["A","A","B","B"]
    src.var["hvg"] = [True,False]
    src.obsm["pca"] = np.arange(8,dtype="float64").reshape(4,2)
    ref,other = tmp_path/"ref.h5ad",tmp_path/"other.zarr"
    src.write_h5ad(ref)
    src.X.sum_duplicates()
    src.X = src.X.tocsc()
    src.obs["cluster"] = ["X","X","Y","Y"]
    src.obsm["pca"][:,1] *= -1
    src.write_zarr(other)
    rules = {"X":{"kind":"numeric","rtol":0,"atol":0,"sparse_layout":True},
             "obsm/pca":{"kind":"pca","rtol":0,"atol":0},"obs/cluster":{"kind":"clusters","min_ari":1,"min_nmi":1},
             "var/hvg":{"kind":"hvg","min_jaccard":1}}
    spec = tmp_path/"contract.json"
    spec.write_text(json.dumps(rules))
    with pytest.raises(Difference):
        anndata_gate.compare(ref,other)
    assert anndata_gate.compare(ref,other,"semantic",spec)["slots"]["obs/cluster"]["ari"] == 1
    src.obsm["pca"][3,1] *= -1
    src.write_zarr(other)
    with pytest.raises(Difference,match="PCA"):
        anndata_gate.compare(ref,other,"semantic",spec)
    rules["obs/_index/values"] = rules["obs/cluster"]
    spec.write_text(json.dumps(rules))
    with pytest.raises(ValueError,match="logical"):
        anndata_gate.compare(ref,other,"semantic",spec)


def test_median_checkpoint_and_multioutput_training(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    torch = pytest.importorskip("torch")
    from bioopt_model import data, study
    source = tmp_path/"cells.tsv"
    source.write_text("id\tdonor\ta\tb\tx\n"+"".join(f"{i}\td{i}\t{i%2}\t{1-i%2}\t{i%2+i/20}\n" for i in range(18)))
    split = tmp_path/"split"
    data.split(source,split,"id","donor",17,[],[],stratify="a")
    spec = {"task":"binary","seeds":[7,11,13],"epochs":2,"patience":1,"target":["a","b"],"features":["x"],
            "training_device":"cpu","candidates":[{"name":"regularized","hidden":[8],"layer_norm":True,"dropout":0.1,
                                                "weight_decay":.001}],"inference":{"repeats":1,"warmup":1}}
    cfg=tmp_path/"study.json"
    cfg.write_text(json.dumps(spec))
    actual_fit = study.net.fit
    captured = {}
    def fit(c,seed,*args):
        rec,weights = actual_fit(c,seed,*args)
        assert weights is not None
        captured[seed] = weights
        return {**rec,"validation_score":{7:.52,11:.94,13:.95}[seed]},weights
    monkeypatch.setattr(study.net,"fit",fit)
    run=tmp_path/"study"
    selection=study.search(split,cfg,run)
    assert selection["selected"]["seed"] == 11 and selection["selected"]["median_validation"] == .94
    with np.load(run/"weights.npz") as stored:
        assert all(np.array_equal(stored[k],v) for k,v in captured[11].items())
    with np.load(run/"validation-selected.npz") as pred:
        assert pred["values"].shape[1] == 2 and pred["outputs"].tolist() == ["a","b"]
    final=study.finalize(run)
    assert final["status"] == "pass" and len(final["scores"]) == 2
    if not torch.cuda.is_available():
        cfg.write_text(json.dumps({**spec,"training_device":"cuda"}))
        with pytest.raises(ValueError,match="CUDA"):
            study.search(split,cfg,tmp_path/"gpu")


def test_single_class_fold_is_rejected_before_binding(tmp_path):
    pytest.importorskip("torch")
    from bioopt_model import data, study
    source, split, run = tmp_path/"data.tsv",tmp_path/"split",tmp_path/"study"
    source.write_text("id\tdonor\ty\tx\n"+"".join(f"{i}\td{i}\t{int(i%2 and i<6)}\t{i}\n" for i in range(8)))
    data.split(source,split,"id","donor",7,["d4","d5"],["d6","d7"])
    spec = {"task":"binary","seeds":[3],"epochs":1,"target":"y","features":["x"],
            "candidates":[{"name":"A","hidden":[2]}],"inference":{"warmup":1,"repeats":1}}
    cfg=tmp_path/"spec.json"
    cfg.write_text(json.dumps(spec))
    study.search(split,cfg,run)
    with pytest.raises(ValueError,match="both classes"):
        study.finalize(run)
    with sqlite3.connect(split/"test-receipt.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM evaluation").fetchone() == (0,)


def test_secondary_clusters_compose_with_donors(tmp_path):
    from bioopt_model import data
    source=tmp_path/"samples.tsv"
    source.write_text("id\tdonor\tcluster\n"+"".join(f"{g}_{i}\td{g}\t{k}\n" for g, pair in
                      enumerate([("a","b"),("b","c"),("c","d"),("e","f"),("g","h"),("i","j")]) for i,k in enumerate(pair)))
    m=data.split(source,tmp_path/"split","id","donor",7,[],[],block_by=["cluster"])
    folds=m["folds"].values()
    assert any({"d0","d1","d2"} <= set(f["groups"]) for f in folds)
    assert sum(len(f["blocking_values"]["cluster"]) for f in folds) == 10
    with pytest.raises(ValueError,match="linked"):
        data.split(source,tmp_path/"bad","id","donor",7,["d0"],["d4"],block_by=["cluster"])


def test_simple_baselines_require_an_improvement_on_every_output():
    np=pytest.importorskip("numpy")
    from bioopt_model import baselines
    x=np.arange(-4.,5.)[:,None]
    y=np.column_stack([x[:,0]**2, x[:,0]**2+1])
    params=baselines.fit(x,y,None)
    assert baselines.check(params,x,y,y,None,"regression",0)["passed"]
    candidate=np.column_stack([y[:,0],np.zeros(len(x))])
    assert not baselines.check(params,x,y,candidate,None,"regression",0)["passed"]


@pytest.mark.parametrize("dtype", ["float32", "float64"])
def test_stored_nullable_floats_mask_and_signed_zero(tmp_path, dtype):
    ad = pytest.importorskip("anndata")
    import h5py
    import numpy as np
    import shutil
    from bioopt import anndata_gate
    ref, candidate = tmp_path / "ref.h5ad", tmp_path / "candidate.h5ad"
    obj = ad.AnnData(np.ones((3, 1)))
    obj.obs["measurement"] = np.ones(3, dtype=dtype)
    obj.write_h5ad(ref)
    with h5py.File(ref, "r+") as h:
        del h["obs/measurement"]
        col = h.create_group("obs/measurement")
        col.attrs.update({"encoding-type": "nullable-float", "encoding-version": "0.1.0"})
        for key, vals in (("values", np.array([0., -1., 7.], dtype=dtype)), ("mask", [False, True, False])):
            slot = col.create_dataset(key, data=vals)
            slot.attrs.update({"encoding-type": "array", "encoding-version": "0.2.0"})
    shutil.copyfile(ref, candidate)
    with h5py.File(candidate, "r+") as h:
        h["obs/measurement/values"][1] = 10.
    assert anndata_gate.compare(ref, candidate)["observations"] == 3
    with h5py.File(candidate, "r+") as h:
        h["obs/measurement/values"][0] = -0.
    with pytest.raises(Difference, match="observed"):
        anndata_gate.compare(ref, candidate)
    with h5py.File(candidate, "r+") as h:
        h["obs/measurement/mask"][2] = True
    with pytest.raises(Difference, match="positions"):
        anndata_gate.compare(ref, candidate)


@pytest.mark.parametrize("engine,version", [("hap.py", "0.3.12"), ("truvari", "5.3.0")])
def test_variant_truth_counts_pinned_tools_and_genotypes(tmp_path, monkeypatch, engine, version):
    import gzip
    from bioopt import variant_benchmark as vb
    truth, query = (tmp_path / f"{name}.vcf.gz" for name in ("truth", "candidate"))
    header = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    for path in (truth, query):
        with gzip.open(path, "wt") as f:
            f.write(header)
        Path(str(path) + ".tbi").touch()
    reference, regions = tmp_path / "ref.fa", tmp_path / "confident.bed"
    for path in (reference, Path(str(reference) + ".fai"), regions):
        path.write_text("fixture")
    monkeypatch.setattr(vb.shutil, "which", lambda name: name)
    def tool(args):
        if len(args) == 2:
            return f"{engine} v{version}\n"
        assert str(regions) in args and str(reference) in args
        prefix = Path(args[args.index("-o") + 1])
        if engine == "hap.py":
            assert args[args.index("--engine") + 1] == "vcfeval"
            Path(str(prefix) + ".summary.csv").write_text(
                "Type,Filter,TRUTH.TP,TRUTH.FN,QUERY.TOTAL,QUERY.UNK,QUERY.FP\n"
                "SNP,ALL,8,2,10,2,0\nSNP,PASS,8,2,10,2,0\n")
        else:
            prefix.mkdir()
            (prefix / "summary.json").write_text(json.dumps(
                {"TP-base_TP-gt": 8, "TP-base_FP-gt": 2, "TP-comp_TP-gt": 8, "TP-comp_FP-gt": 2, "FN": 0, "FP": 0}))
        return ""
    monkeypatch.setattr(vb, "run_tool", tool)
    args = (truth, query, reference, regions, engine)
    assert vb.benchmark(*args, version, 1., 1.)["status"] == "different"
    assert vb.benchmark(*args, version, .8, .8)["status"] == "pass"
    with pytest.raises(ValueError, match="version mismatch"):
        vb.benchmark(*args, version[:-1] + "8", .8, .8)


def test_simple_baselines_enforced_in_search_and_sealed_test(tmp_path):
    pytest.importorskip("torch")
    from bioopt_model import data, study
    source, split, config = tmp_path/"samples.tsv", tmp_path/"split", tmp_path/"config.json"
    source.write_text("id\tgroup\tx\ty\n" + "".join(
        f"{g}-{i}\td{g}\t{i}\t{i*i}\n" for g in range(9) for i in range(-3, 4)))
    data.split(source, split, "id", "group", 13, [], [])
    spec = {"task": "regression", "target": "y", "features": ["x"], "seeds": [11], "epochs": 70,
            "patience": 15, "baseline_min_gain": 0, "candidates": [{"name": "net", "hidden": [16, 8], "lr": .03}],
            "inference": {"repeats": 1, "warmup": 1}}
    config.write_text(json.dumps(spec))
    study.search(split, config, tmp_path/"study")
    selection = json.loads((tmp_path / "study/study.json").read_bytes())
    assert selection["trials"][0]["simple_baselines"]["passed"]
    final = study.finalize(tmp_path/"study")
    assert final["simple_baselines"]["passed"] and final["simple_baselines"]["metric"] == "rmse"
    config.write_text(json.dumps({**spec, "baseline_min_gain": 100}))
    with pytest.raises(ValueError, match="configured baselines"):
        study.search(split, config, tmp_path/"impossible")


def test_variant_evaluator_container_mounts_inputs_read_only(tmp_path):
    from bioopt.variant_benchmark import command_paths
    inputs = [tmp_path / n for n in ("a.vcf.gz", "b.vcf.gz", "genome.fa", "confident.bed")]
    for p in inputs:
        p.touch()
    Path(str(inputs[2]) + ".fai").touch()
    image = "registry/hap.py@sha256:" + "7" * 64
    cmd, mapped, output = command_paths(*inputs, tmp_path / "work", "hap.py", image, "/opt/hap.py/bin/hap.py")
    assert cmd[-2:] == [image, "/opt/hap.py/bin/hap.py"] and "--pull" in cmd and "never" in cmd
    assert mapped == ["/bioopt/" + n for n in ("truth.vcf.gz", "query.vcf.gz", "ref.fa", "regions.bed")]
    assert output == "/bioopt/out/evaluation"
    assert all(str(p) + ":" + dest + ":ro" in cmd for p, dest in zip(inputs, mapped))
    assert str(inputs[2]) + ".fai:/bioopt/ref.fa.fai:ro" in cmd
    with pytest.raises(ValueError, match="sha256"):
        command_paths(*inputs, tmp_path, "hap.py", "registry/hap.py:latest", None)


@pytest.mark.parametrize("reject_case", [False, True])
def test_frozen_confirmation_reopen_and_deployment(tmp_path, monkeypatch, capsys, reject_case):
    import shutil
    root, contract = tmp_path / "run", tmp_path / "contract"
    contract.mkdir()
    source = tmp_path / "cost.txt"
    source.write_text("100")
    (contract / "case.py").write_text("from pathlib import Path\nimport sys\nsys.exit(int(Path('cost.txt').read_text()) < int(sys.argv[1]))")
    cfg = {"metric": "cost", "seeds": [1, 2, 3], "files": ["case.py"], "gate": ["{python}", "-c", "pass"],
           "benchmark": ["{python}", "-c", "import json;print(json.dumps({'cost':int(open('cost.txt').read())}))"],
           "heldout_checks": {"rare": ["{python}", "{spec}/case.py", "90" if reject_case else "20"],
                              "small": ["{python}", "{spec}/case.py", "0"]}}
    (contract / "config.json").write_text(json.dumps(cfg))
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["autoopt", "--run", str(root), *map(str, args)])
        autoopt.main()
        return json.loads(capsys.readouterr().out)
    def trial(value):
        active = run("start", "--idea", "change cost")["active"]["id"]
        tree = root / active
        (tree / source.name).write_text(str(value))
        subprocess.run(["git", "-C", str(tree), "-c", "user.name=T", "-c", "user.email=t@example.org",
                        "-c", "commit.gpgSign=false", "commit", "-qam", f"cost {value}"], check=True)
        run("score")
    run("init", "--file", source, "--config", contract / "config.json")
    run("baseline")
    trial(80)
    assert not (root / "logs/heldout-checks").exists()
    state = run("finish")
    assert state["paired"]["confirmed"]
    assert control.delivery_confirmed(state) is (not reject_case)
    assert state["heldout_checks"]["small"] == {"baseline": "pass", "winner": "pass"}
    evidence = (root / "confirmation.json").read_bytes()
    if reject_case:
        assert state["heldout_checks"]["rare"]["winner"] == "failed" and (root / "candidate.patch").is_file()
        return
    assert (root / "winner.patch").is_file()
    draft = run("ship", "--mode", "pr", "--branch", "faster", "--base", "main")
    assert "BioOpt" in str(draft) and "rare" in str(draft) and state["contract_sha256"] in str(draft)
    relocated = tmp_path / "relocated"
    shutil.copytree(contract, relocated)
    verify = ("verify-deployment", "--config", relocated / "config.json", "--baseline-tree", root / "A0",
              "--candidate-tree", root / "A1", "--out")
    checked = run(*verify, tmp_path / "verification")
    assert checked["status"] == "pass" and checked["revisions"]["candidate"]["checks"]["case-rare"] == "pass"
    (relocated / "case.py").write_text("raise SystemExit(1)")
    with pytest.raises(autoopt.RunError, match="same frozen contract"):
        run(*verify, tmp_path / "wrong")
    run("reopen", "--reason", "Inspect again")
    again = run("finish")
    assert again["paired"] == state["paired"] and (root / "confirmation.json").read_bytes() == evidence
    run("reopen", "--reason", "Explore a different change")
    trial(50)
    changed = run("finish")
    assert changed["confirmation"]["status"] == "spent" and not control.delivery_confirmed(changed)
    assert "paired" not in changed and not (root / "winner.patch").exists()
    assert (root / "candidate.patch").is_file() and (root / "confirmation.json").read_bytes() == evidence


def test_reported_token_budget_counts_cached_input_once():
    state = {"created_at": control.now(), "trials": [], "usage": [{"input": 100, "cached_input": 90, "output": 5}]}
    spec = {"max_trials": 2, "max_reported_tokens": 106}
    control.check_budget(state, spec, ValueError)
    with pytest.raises(ValueError, match="reported-token budget has been reached"):
        control.check_budget(state, {**spec, "max_reported_tokens": 105}, ValueError)
    state["usage"][0]["output"] = None
    with pytest.raises(ValueError, match="complete input and output"):
        control.check_budget(state, spec, ValueError)
