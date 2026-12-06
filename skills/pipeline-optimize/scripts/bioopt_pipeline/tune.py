"""Bounded end-to-end trials of the bundled projection workflow, with frozen inputs and output gates."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from statistics import median

from bioopt.common import Difference
from bioopt.variants import compare

from .files import checksum, dump
from .profile import MIB, profile
from .vcf import index_path


class WorkflowFailed(ValueError):
    """A workflow invocation failed and its engine log is available in the run directory."""


def workflows():
    local = Path(__file__).resolve().parents[2] / "workflows"
    if local.is_dir():
        return local
    from auto_optimize.cli import bundled_root

    return Path(bundled_root()) / "pipeline-optimize" / "workflows"


def trial_settings(text):
    shards, sep, gap = text.partition(",")
    if not sep or not shards.isdecimal() or not gap.isdecimal() or not 1 <= int(shards) <= 100000:
        raise ValueError("trials use SHARDS,GAP with positive shards and nonnegative gap")
    return int(shards), int(gap)


def run_workflow(args, binary, folder, settings, tuned=None):
    folder.mkdir()
    shards, gap = settings
    templates = workflows()
    if args.engine == "nextflow":
        cfg = tuned / "trial.config" if tuned else folder / "budget.config"
        if not tuned:
            cfg.write_text(f"executor.cpus = {args.cores}\nexecutor.memory = {args.memory_mib}.MB\n")
        argv = [
            binary,
            "-c",
            str(cfg),
            "run",
            str(templates / "main.nf"),
            "--input",
            str(args.input),
            "--shards",
            str(shards),
            "--gap",
            str(gap),
            "--outdir",
            "output",
        ]
        gathered = folder / "output" / "gathered"
    else:
        budget = (
            ["--profile", str(tuned)]
            if tuned
            else ["--cores", str(args.cores), "--resources", f"mem_mb={args.memory_mib * MIB // 10**6}"]
        )
        argv = [
            binary,
            "-s",
            str(templates / "Snakefile"),
            *budget,
            "--benchmark-extended",
            "--config",
            f"input={args.input}",
            f"shards={shards}",
            f"gap={gap}",
        ]
        gathered = folder / "gathered"
    dump(folder / "command.json", argv)
    with (folder / "engine.log").open("wb") as output:
        start = time.perf_counter()
        code = subprocess.run(
            argv, cwd=folder, stdout=output, stderr=subprocess.STDOUT, check=False
        ).returncode
        wall = time.perf_counter() - start
    if code:
        raise WorkflowFailed(f"{args.engine} exited {code}, see {folder / 'engine.log'}")
    nf = args.engine == "nextflow"
    measured = profile(
        folder / "trace.tsv" if nf else None,
        None if nf else [str(folder / "bench")],
        folder / "profile",
        args.headroom,
        args.cores,
        args.memory_mib,
        args.usd_per_vcpu_hour,
        args.usd_per_gib_hour,
        args.samples,
    )
    tasks = measured["processes"]
    if any(t["successful_retries"] or t["states"] != {"COMPLETED": t["completed_jobs"]} for t in tasks):
        raise WorkflowFailed(f"trial used cached, retried or incomplete tasks: {folder}")
    stats = json.loads((gathered / "gather.json").read_bytes())
    row = {
        "wall_seconds": wall,
        "fetches": stats["fetches"],
        "visited": stats["visited"],
        "records": stats["records"],
        "estimated_compute_usd_per_sample": measured["estimated_compute_usd_per_sample"],
    }
    for key, result, fn in (
        ("peak_rss", "max_task_rss_bytes", max),
        ("read_bytes", "task_read_bytes", sum),
        ("write_bytes", "task_write_bytes", sum),
    ):
        vals = [task[key] for task in tasks]
        row[result] = fn(vals) if None not in vals else None
    return gathered / "calls.vcf.gz", row


def publish(path, result):
    temp = path.with_suffix(".tmp")
    dump(temp, result)
    temp.replace(path)


def doctor(args):
    import importlib.util
    from .truth import ENGINES

    checks = {name: bool(shutil.which(name)) for name in (args.engine, "bioopt")}
    checks["pysam"] = importlib.util.find_spec("pysam") is not None
    if args.truth:
        docker = shutil.which("docker")
        checks["docker"] = bool(docker)
        for engine in ENGINES.values():
            image = engine["container"]
            try:
                checks[image] = bool(docker) and subprocess.run(
                    [docker, "image", "inspect", image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=15).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                checks[image] = False
    return {"status": "pass" if all(checks.values()) else "error", "local_prerequisites": checks}


def tune(args):
    from .truth import evaluate, open_lock

    args.input = args.input.resolve()
    if (args.bundle is None) != (args.companion_query is None):
        raise ValueError("a truth bundle and the other variant class's gathered query are required together")
    if not args.bundle and args.manifest_sha256:
        raise ValueError("--manifest-sha256 requires --bundle")
    if min(args.rounds, args.cores, args.memory_mib, args.samples) < 1:
        raise ValueError("rounds and resource budgets must be positive")
    base = trial_settings(args.baseline)
    candidates = list(dict.fromkeys(trial_settings(t) for t in (args.trial or ["4,4096"])))
    cases = [("baseline", base)] + [(f"trial-{i + 1}", t) for i, t in enumerate(candidates)]
    planned = 1 + args.rounds * len(cases)
    if args.max_workflow_runs is not None and planned > args.max_workflow_runs:
        raise ValueError(f"planned {planned} workflow launches exceed --max-workflow-runs {args.max_workflow_runs}")

    if args.plan_only:
        return {"planned_workflow_runs": planned, "calibration_runs": 1, "rounds": args.rounds,
                "settings_per_round": len(cases), "engine": args.engine, "truth_evaluation": bool(args.bundle)}
    if args.out is None:
        raise ValueError("--out is required to execute a workflow trial")
    args.out = args.out.absolute()
    binary = shutil.which(args.engine)
    if not binary or not shutil.which("bioopt"):
        raise ValueError(f"install {args.engine} and bioopt on PATH")
    source = args.input / "calls.vcf.gz"
    inputs = [source, index_path(source), args.input / "targets.bed", args.input / "reference.fa.fai"]
    if args.expected:
        inputs.append(args.expected.resolve())
    if args.bundle:
        inputs.extend(
            [
                args.companion_query.resolve(),
                index_path(args.companion_query).resolve(),
                (args.bundle / "manifest.json").resolve(),
            ]
        )
    inputs = {str(p): checksum(p) for p in inputs}
    pinned = (
        (args.manifest_sha256 or inputs[str((args.bundle / "manifest.json").resolve())])
        if args.bundle
        else None
    )
    version_cmd = [binary, "-version" if args.engine == "nextflow" else "--version"]
    banner = subprocess.run(version_cmd, capture_output=True, text=True, check=False)
    version = re.search(r"\b\d+\.\d+\.\d+\b", banner.stdout)
    if banner.returncode or not version:
        raise ValueError(f"could not determine {args.engine} version")
    templates = workflows()
    scripts = ["main.nf", "nextflow.config"] if args.engine == "nextflow" else ["Snakefile"]
    args.out.mkdir(parents=True, exist_ok=False)
    receipt = args.out / "study.json"
    report = {
        "status": "running",
        "engine": args.engine,
        "version": version[0],
        "inputs": inputs,
        "rounds": args.rounds,
        "planned_workflow_runs": planned,
        "evidence": "exploratory resource and timing measurements on the configured inputs and host",
        "workflow_sha256": {s: checksum(templates / s) for s in scripts},
        "resources": {"cores": args.cores, "memory_mib": args.memory_mib, "headroom": args.headroom},
        "settings": {name: {"shards": t[0], "gap": t[1]} for name, t in cases},
        "runs": [],
    }
    publish(receipt, report)
    try:
        baseline, _ = run_workflow(args, binary, args.out / "calibration", base)
        expected = args.expected or baseline
        compare(expected, baseline, pre_normalized=True)
        quality_cache = {}

        def gate(path, folder):
            strict = compare(expected, path, pre_normalized=True)
            if not args.bundle:
                return {"strict": strict}
            digest = checksum(path)
            if digest not in quality_cache:
                small, sv = (
                    (path, args.companion_query) if args.kind == "small" else (args.companion_query, path)
                )
                quality = evaluate(args.bundle, small, sv, folder / "quality", pinned)
                quality_cache[digest] = {
                    "status": quality["status"],
                    "receipt": str((folder / "quality" / "evaluation.json").relative_to(args.out)),
                }
            truth = quality_cache[digest]
            if truth["status"] != "pass":
                raise Difference(f"truth gate failed: {truth['receipt']}")
            return {"strict": strict, "truth": truth}

        gate(baseline, args.out / "calibration")
        for i in range(args.rounds):
            for name, setting in cases if i % 2 == 0 else reversed(cases):
                folder = args.out / f"round-{i + 1}-{name}"
                row = {}
                try:
                    vcf, row = run_workflow(
                        args,
                        binary,
                        folder,
                        setting,
                        args.out / "calibration" / "profile" if name != "baseline" else None,
                    )
                    row.update(status="pass", gates=gate(vcf, folder))
                except Difference as exc:
                    row.update(status="different", detail=str(exc))
                except WorkflowFailed as exc:
                    row.update(status="error", detail=str(exc))
                report["runs"].append({"round": i + 1, "case": name, "directory": folder.name, **row})
                publish(receipt, report)
        if any(checksum(Path(path)) != digest for path, digest in inputs.items()):
            raise ValueError("benchmark inputs changed during the study")
        if args.bundle:
            open_lock(args.bundle, pinned)
        eligible = {}
        for name, _ in cases:
            runs = [r for r in report["runs"] if r["case"] == name]
            if len(runs) == args.rounds and all(r["status"] == "pass" for r in runs):
                eligible[name] = {
                    k: median(r[k] for r in runs) if all(r[k] is not None for r in runs) else None
                    for k in (
                        "wall_seconds",
                        "max_task_rss_bytes",
                        "task_read_bytes",
                        "task_write_bytes",
                        "estimated_compute_usd_per_sample",
                        "fetches",
                        "visited",
                    )
                }
        axes = [
            k
            for k in ("wall_seconds", "max_task_rss_bytes", "task_read_bytes", "task_write_bytes")
            if eligible and all(v[k] is not None for v in eligible.values())
        ]

        def dominates(a, b):
            return all(a[k] <= b[k] for k in axes) and any(a[k] < b[k] for k in axes)

        front = [
            name for name, row in eligible.items() if not any(dominates(x, row) for x in eligible.values())
        ]
        excluded = {
            name: [r["detail"] for r in report["runs"] if r["case"] == name and r["status"] != "pass"]
            for name, _ in cases
            if name not in eligible
        }
        status = "pass" if "baseline" in eligible and len(eligible) > 1 else "different"
        if status != "pass" and any(r["status"] == "error" for r in report["runs"]):
            status = "error"
        report.update(status=status, medians=eligible, pareto_axes=axes, pareto=front, excluded=excluded)
    except Difference as exc:
        report.update(status="different", detail=str(exc))
    except (OSError, ValueError, ImportError, KeyError, TypeError) as exc:
        report.update(status="error", detail=str(exc))
    publish(receipt, report)
    return {
        key: report[key]
        for key in ("status", "detail", "evidence", "planned_workflow_runs", "medians", "pareto_axes", "pareto", "excluded")
        if key in report
    }
