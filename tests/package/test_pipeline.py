"""Regression tests for interval ownership, real workflow file schemas and frozen truth gates."""

import gzip
import hashlib
import json
from pathlib import Path

import pytest
from bioopt import cli as bio
from bioopt_pipeline import intervals, profile, truth, vcf
from bioopt_pipeline.cli import parser
from bioopt_pipeline.tune import trial_settings


def write(path, s):
    path.write_text(s, encoding="utf-8")
    return path


def fixture_vcf(folder, name, records, *, sample="S", size=100):
    pysam = pytest.importorskip("pysam")
    p = folder / (name + ".vcf")
    hdr = (
        "##fileformat=VCFv4.2\n"
        + f"##contig=<ID=b,length={size}>\n"
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        + '##FORMAT=<ID=PL,Number=G,Type=Integer,Description="Phred likelihoods">\n'
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + sample
        + "\n"
    )
    write(p, hdr + "".join(records))
    gz = Path(str(p) + ".gz")
    pysam.tabix_compress(str(p), str(gz))
    pysam.tabix_index(str(gz), preset="vcf")
    return gz


def snp(pos, ref="A", alt="G", sample="0|1:90:90,0,99"):
    return f"b\t{pos}\t.\t{ref}\t{alt}\t60\tPASS\t.\tGT:GQ:PL\t{sample}\n"


def test_covered_bases_and_sorted_intersection(tmp_path):
    fai = write(tmp_path / "ref.fai", "b\t1000\na\t50\n")
    bed = write(tmp_path / "input.bed", "a\t10\t12\nb\t20\t31\nb\t10\t14\nb\t12\t15\n")
    plan = tmp_path / "shards"
    assert intervals.scatter(bed, fai, 4, plan) == {"bases": 18, "shards": 4}
    parts = list(intervals.read_shards(plan, fai))
    data = json.loads((plan / "shards.json").read_text())
    assert [p["bases"] for p in data["parts"]] == [5, 5, 4, 4]
    actual = [
        (c, pos)
        for _, p in parts
        for c, a, b in intervals.bed_rows(p, intervals.reference_order(fai))
        for pos in range(a, b)
    ]
    assert actual == [(0, pos) for pos in [*range(10, 15), *range(20, 31)]] + [(1, 10), (1, 11)]
    with pytest.raises(ValueError, match="sorted"):
        intervals.intersection(bed, bed, fai, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()
    other = write(tmp_path / "rhs", "b\t14\t22\na\t10\t11\n")
    sorted_bed = write(tmp_path / "lhs", "b\t10\t15\nb\t20\t31\na\t10\t12\n")
    assert intervals.intersection(sorted_bed, other, fai, tmp_path / "cross") == {"intervals": 3, "bases": 4}
    write(parts[0][1], "b\t0\t1\n")
    with pytest.raises(ValueError, match="digest"):
        list(intervals.read_shards(plan, fai))


def test_indexed_anchor_projection_preserves_genotypes_duplicate_rows_and_context(tmp_path):
    fai = write(tmp_path / "ref.fai", "b\t100\n")
    # The deletion overlaps later intervals but belongs only to the shard holding its POS.
    records = [snp(2, "A" * 12, "A"), snp(5), snp(5), snp(10), snp(15), snp(16), snp(25)]
    source = fixture_vcf(tmp_path, "target", records)
    target = write(tmp_path / "target.bed", "b\t1\t5\nb\t9\t10\nb\t15\t17\nb\t40\t41\n")
    stats = []
    for gap in (0, 100):
        f = tmp_path / f"g{gap}"
        stats.append(vcf.project(source, target, fai, f, gap, 100))
        with gzip.open(f / "calls.vcf.gz", "rt") as stream:
            assert [row for row in stream if row[0] != "#"] == [records[i] for i in (0, 1, 2, 3, 5)]
    assert [s["fetches"] for s in stats] == [4, 1]
    plan = tmp_path / "shards"
    intervals.scatter(target, fai, 8, plan, source)
    parts = tmp_path / "parts"
    tasks = list(intervals.read_shards(plan, fai))
    for i, bed in tasks:
        vcf.project(source, bed, fai, parts / i, 50, 100, plan / "shards.json")
    result = vcf.gather(plan, parts, fai, tmp_path / "joined")
    assert result["records"] == 5 and result["shards"] == 8
    assert gzip.decompress((tmp_path / "joined" / "calls.vcf.gz").read_bytes()) == gzip.decompress(
        (tmp_path / "g0" / "calls.vcf.gz").read_bytes()
    )
    (parts / tasks[-1][0]).rename(tmp_path / "removed")
    with pytest.raises(ValueError, match="missing"):
        vcf.gather(plan, parts, fai, tmp_path / "incomplete")
    assert not (tmp_path / "incomplete").exists()
    other = fixture_vcf(tmp_path, "different", [snp(2, sample="1|0:90:99,0,90")])
    with pytest.raises(ValueError, match="scatter input"):
        vcf.project(other, tasks[0][1], fai, tmp_path / "bad", 0, 100, plan / "shards.json")
    bad = fixture_vcf(tmp_path, "wrong-reference", [snp(2)], size=101)
    with pytest.raises(ValueError, match="reference"):
        vcf.project(bad, target, fai, tmp_path / "wrong", 0, 100)


def test_empty_projection_and_csi(tmp_path):
    pysam = pytest.importorskip("pysam")
    n = 2**29 + 100
    fai = write(tmp_path / "ref.fai", f"b\t{n}\n")
    source = fixture_vcf(tmp_path, "test", [snp(3)], size=n)
    dest = tmp_path / "projected"
    assert vcf.project(source, write(tmp_path / "bed", "b\t24\t25\n"), fai, dest, 0, 100)["records"] == 0
    assert (dest / "calls.vcf.gz.csi").is_file()
    with pysam.TabixFile(str(dest / "calls.vcf.gz"), index=str(dest / "calls.vcf.gz.csi")) as reader:
        assert list(reader.fetch()) == []


def test_profiles_nextflow_missing_retry_logical_vs_physical_and_cost(tmp_path):
    trace = write(
        tmp_path / "trace.tsv",
        "process\tname\tstatus\trealtime\tduration\t%cpu\tpeak_rss\tread_bytes\twrite_bytes\trchar\tcpus\tmemory\n"
        "-\tA (x)\tCOMPLETED\t1m 2s\t63s\t150%\t2 MB\t0\t1024\t8 KB\t2\t1 GB\n"
        "A\tA (y)\tCACHED\t500000\t1000000\t100\t1 GB\t1000\t0\t99\t2\t1 GB\n"
        "B\tB\tFAILED\t1000\t2000\t10\t-\t-\t-\t-\t1\t1 GB\n",
    )
    res = profile.profile(trace, [], tmp_path / "r", 1.25, 4, 100, 1.0, None, 1)
    a, b = res["processes"]
    assert (a["seconds"], a["duration_sum_seconds"], a["peak_rss"], a["read_bytes"], a["rchar"]) == (
        62,
        63,
        2 * 2**20,
        0,
        8192,
    )
    assert a["cpu_seconds"] == 93 and a["trial"] == {"cpus": 2, "memory_mib": 3}
    assert b["trial"] == {} and b["failed_task_seconds"] == 1
    assert res["estimated_compute_usd_per_sample"] == pytest.approx(125 / 3600)
    assert "withName: 'A'" in (tmp_path / "r" / "trial.config").read_text()
    with pytest.raises(ValueError, match="prices"):
        profile.profile(trace, [], tmp_path / "bad", 1, 4, 100, -1, None, 1)


def test_snakemake_tsv_and_jsonl_repeats_units_and_limits(tmp_path):
    tsv = write(
        tmp_path / "job.tsv",
        "s\tmax_rss\tio_in\tio_out\tcpu_time\tthreads\tresources\n"
        "3\t4\t2\t1\t5\t2\t{'mem_mb': 8}\n5\t6\t4\t1\t7\t2\t{'mem_mb': 8}\n",
    )
    JSON = write(
        tmp_path / "app.jsonl",
        json.dumps({"rule_name": ["other"], "s": 1, "max_rss": 25, "resources": {}}) + "\n",
    )
    report = profile.profile(
        None, ["project=" + str(tsv), str(JSON)], tmp_path / "profile", 1.0, 8, 20, 1, 1, 1
    )
    a, b = report["processes"]
    assert (a["seconds"], a["peak_rss"], a["read_bytes"], a["measurements"]) == (4, 6 * 2**20, 3 * 2**20, 2)
    assert a["max_requested_memory_bytes"] == 8 * 10**6
    assert b["trial"] == {} and b["memory_over_budget"] and report["estimated_compute_usd_per_sample"] is None
    config = json.loads((tmp_path / "profile" / "config.yaml").read_text())
    assert config["set-resources"]["project"]["mem_mb"] == 7
    with pytest.raises(ValueError, match="twice"):
        list(profile.snakemake(["project=" + str(tsv)] * 2))


@pytest.mark.parametrize("peak,cpu,overrides", [
    (5, 0, {"set-resources": {"project": {"mem_mb": 6}}}),
    (0, 1, {"set-threads": {"project": 1}}),
    (0, 0, {}),
])
def test_snakemake_profile_omits_empty_rule_overrides(tmp_path, peak, cpu, overrides):
    benchmark = write(tmp_path / "task.tsv", f"s\tmax_rss\tcpu_time\tthreads\n1\t{peak}\t{cpu}\t2\n")
    out = tmp_path / "profile"
    profile.profile(None, ["project=" + str(benchmark)], out, 1.0, 4, 100, None, None, 1)
    config = json.loads((out / "config.yaml").read_bytes())
    assert config == {"cores": 4, "resources": {"mem_mb": 104}, **overrides}


def make_lock_args(folder):
    pysam = pytest.importorskip("pysam")
    ref = write(folder / "ref.fa", ">b\n" + "A" * 100 + "\n")
    pysam.faidx(str(ref))
    small = fixture_vcf(folder, "small", [snp(10)])
    sv = fixture_vcf(folder, "sv", [snp(25, "A" * 51, "A")])
    smallbed = write(folder / "small.bed", "b\t0\t55\n")
    svbed = write(folder / "sv.bed", "b\t20\t100\n")
    region = write(folder / "region.bed", "b\t15\t90\n")
    return parser().parse_args(
        [
            "lock",
            "--preset",
            "custom",
            "--sample",
            "S",
            "--reference",
            str(ref),
            "--small-truth",
            str(small),
            "--sv-truth",
            str(sv),
            "--small-bed",
            str(smallbed),
            "--sv-bed",
            str(svbed),
            "--stratum",
            "difficult=" + str(region),
            "--out",
            str(folder / "lock"),
        ]
    )


def test_truth_lock_masks_publishers_and_digest(tmp_path, monkeypatch):
    args = make_lock_args(tmp_path)
    md5 = hashlib.md5(args.small_truth.read_bytes()).hexdigest()
    args.checksums = [write(tmp_path / "published.md5", md5 + " *" + args.small_truth.name + "\n")]
    locked = truth.lock(args)
    digest = locked["manifest_sha256"]
    assert (args.out / "small-stratum-0.bed").read_text() == "b\t15\t55\n"
    assert (args.out / "sv-stratum-0.bed").read_text() == "b\t20\t90\n"
    assert truth.open_lock(args.out, digest)[0]["files"]["small_truth"]["supplied_checksums"]["md5"] == md5
    with pytest.raises(ValueError, match="manifest digest"):
        truth.open_lock(args.out, "a" * 64)
    calls = []

    def fake(truth_vcf, query, ref, mask, **opts):
        calls.append((opts["engine"], mask.name))
        if opts["engine"] == "hap.py":
            assert len(opts["strata"]) == 1
            return {
                "status": "pass",
                "classes": {},
                "strata": {n: {"status": "pass", "classes": {}} for n in opts["strata"]},
            }
        if mask.name.endswith("-0.bed"):
            raise truth.NoEvaluableVariants("empty")
        return {"status": "pass", "classes": {}}

    monkeypatch.setattr(truth, "benchmark", fake)
    report = truth.evaluate(args.out, args.small_truth, args.sv_truth, tmp_path / "evaluation", digest)
    assert (
        report["status"] == "different"
        and report["evaluations"]["sv"]["strata"]["difficult"]["status"] == "not_evaluable"
    )
    assert calls == [("hap.py", "small.bed"), ("truvari", "sv.bed"), ("truvari", "sv-stratum-0.bed")]
    write(args.out / "small.bed", "b\t0\t100\n")
    with pytest.raises(ValueError, match="mask changed"):
        truth.open_lock(args.out, digest)
    args.out = tmp_path / "other"
    write(args.checksums[0], "f" * 32 + " *" + args.small_truth.name + "\n")
    with pytest.raises(ValueError, match="publisher md5"):
        truth.lock(args)
    assert not args.out.exists()


def test_q100_refuses_custom_fixture_missing_provenance(tmp_path):
    args = make_lock_args(tmp_path)
    args.preset = "q100-grch38"
    args.sample = "HG002"
    with pytest.raises(ValueError, match="checksum"):
        truth.lock(args)
    args.checksums = [write(tmp_path / "publisher.md5", "a" * 32 + "  small.vcf.gz\n")]
    with pytest.raises(ValueError, match="GRCh38"):
        truth.lock(args)
    assert not args.out.exists()


def test_cli_dispatch_and_failure_codes(tmp_path, capsys):
    fai = write(tmp_path / "ref.fai", "b\t20\n")
    bed = write(tmp_path / "bad.bed", "b\t19\t21\n")
    assert (
        bio.main(
            [
                "pipeline",
                "scatter",
                str(bed),
                "--fai",
                str(fai),
                "--shards",
                "2",
                "--out",
                str(tmp_path / "x"),
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    with pytest.raises(ValueError, match="SHARDS,GAP"):
        trial_settings("-1,0")


def test_success_only_retry_is_incomplete(tmp_path):
    tsv = write(
        tmp_path / "nf.tsv",
        "name\tstatus\trealtime\tattempt\tpeak_rss\tcpus\nP\tCOMPLETED\t1000\t2\t4000\t1\n",
    )
    r = profile.profile(tsv, [], tmp_path / "profile", 1, 2, 256, 1, None, 1)
    assert r["processes"][0]["successful_retries"] == 1
    assert r["processes"][0]["trial"] == {} and r["estimated_compute_usd_per_sample"] is None


def test_study_rejects_reordered_pl_and_continues_after_failed_trial(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bioopt_pipeline import tune

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    source = fixture_vcf(inputs, "calls", [snp(10)])
    wrong = fixture_vcf(tmp_path, "reordered", [snp(10, sample="0|1:90:0,90,99")])
    write(inputs / "targets.bed", "b\t1\t20\n")
    write(inputs / "reference.fa.fai", "b\t100\n")
    monkeypatch.setattr(tune.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        tune.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="9.27.0")
    )

    def workflow(args, binary, folder, settings, tuned=None):
        folder.mkdir()
        if settings[0] == 3:
            raise tune.WorkflowFailed("out of memory")
        return (wrong if settings[0] == 2 else source), {
            "wall_seconds": 10 / settings[0],
            "max_task_rss_bytes": 100,
            "task_write_bytes": None,
            "task_read_bytes": 0,
            "estimated_compute_usd_per_sample": None,
            "fetches": 4,
            "visited": 4,
            "records": 1,
        }

    monkeypatch.setattr(tune, "run_workflow", workflow)
    out = tmp_path / "study"
    args = parser().parse_args(
        [
            "tune",
            "--engine",
            "snakemake",
            "--input",
            str(inputs),
            "--expected",
            str(source),
            "--trial",
            "2,0",
            "--trial",
            "3,0",
            "--trial",
            "4,0",
            "--rounds",
            "2",
            "--out",
            str(out),
        ]
    )
    result = tune.tune(args)
    assert result["status"] == "pass" and result["pareto"] == ["trial-3"]
    state = json.loads((out / "study.json").read_bytes())
    assert set(state["excluded"]) == {"trial-1", "trial-2"} and set(state["medians"]) == {
        "baseline",
        "trial-3",
    }
    assert [r["case"] for r in state["runs"] if r["round"] == 2] == [
        "trial-3",
        "trial-2",
        "trial-1",
        "baseline",
    ]
    assert {r["status"] for r in state["runs"] if r["case"] == "trial-1"} == {"different"}
    assert "task_write_bytes" not in state["pareto_axes"]


def test_pinned_engine_version_is_reused_between_strata(monkeypatch):
    from bioopt import variant_benchmark as vb

    calls = []

    def read_version(argv):
        calls.append(argv)
        return "truvari v5.3.0"

    monkeypatch.setattr(vb, "run_tool", read_version)
    image = "example/truvari@sha256:" + "a" * 64
    vb.image_banner.cache_clear()
    try:
        assert vb.image_banner(image, "truvari", "version") == vb.image_banner(image, "truvari", "version")
        assert len(calls) == 1 and "-v" not in calls[0]
        assert vb.image_banner(image, "/other/truvari", "version") == "truvari v5.3.0"
        assert len(calls) == 2
    finally:
        vb.image_banner.cache_clear()


def test_frozen_class_support_and_engine_disagreement(tmp_path, monkeypatch):
    args = make_lock_args(tmp_path)
    args.require_class = ["difficult=INDEL"]
    args.max_engine_delta = .02
    args.small_min_precision = args.small_min_recall = .8
    locked = truth.lock(args)
    good = {"truth_tp": 100, "fn": 0, "query_tp": 100, "fp": 0, "precision": 1., "recall": 1.}
    def engine(a, b, ref, mask, **opts):
        if opts["engine"] == "truvari":
            return {"status": "pass", "classes": {"SV": good}}
        classes = {"SNP": good, "INDEL": good}
        scoped = dict(classes)
        if opts["hap_engine"] == "xcmp":
            scoped.pop("INDEL")
            scoped["SNP"] = {**good, "truth_tp": 90, "fn": 10, "recall": .9}
        return {"status": "pass", "classes": classes, "strata": {
            name: {"status": "pass", "classes": scoped} for name in opts["strata"]}}
    monkeypatch.setattr(truth, "benchmark", engine)
    result = truth.evaluate(args.out, args.small_truth, args.sv_truth, tmp_path / "eval", locked["manifest_sha256"])
    cross = result["evaluations"]["small"]["engine_agreement"]
    assert result["status"] == cross["status"] == "different"
    assert cross["absolute_differences"]["difficult"]["SNP"]["recall"] == pytest.approx(.1)
    assert cross["xcmp"]["strata"]["difficult"]["missing_required_classes"] == ["INDEL"]


def test_plan_and_limit_before_invoking_workflow(tmp_path, monkeypatch):
    from bioopt_pipeline import tune
    def forbidden(*args, **kwargs):
        pytest.fail("budget check launched a workflow or looked up the engine")
    monkeypatch.setattr(tune.shutil, "which", forbidden)
    args = parser().parse_args(["tune", "--engine", "nextflow", "--input", str(tmp_path), "--rounds", "3", "--plan-only"])
    assert tune.tune(args)["planned_workflow_runs"] == 7
    args.plan_only, args.max_workflow_runs = False, 6
    with pytest.raises(ValueError, match="planned 7"):
        tune.tune(args)
