"""CLI for indexed genome kernels, workflow profiles and locked truth comparisons."""

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

from . import intervals, profile, vcf


def parser():
    p = argparse.ArgumentParser(prog="bioopt pipeline")
    commands = p.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="check local workflow and truth-evaluation prerequisites")
    doctor.add_argument("--engine", choices=("nextflow", "snakemake"), required=True)
    doctor.add_argument("--truth", action="store_true", help="check Docker access and both pinned images locally")
    for name, help_text in [
        ("intersect", "intersect two reference-ordered BED masks"),
        ("scatter", "balance disjoint shards by covered reference bases"),
        ("project", "fetch and retain VCF records owned by target POS anchors"),
        ("gather", "verify shards, concatenate records and rebuild the index"),
        ("tune", "run measured, gated trials of the bundled scatter/project/gather workflow"),
        ("profile", "read real workflow measurements and generate trial resource settings"),
        ("lock", "freeze a local truth release, reference, masks, engines and thresholds"),
        ("evaluate", "evaluate gathered calls against the locked small-variant and SV truth"),
    ]:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--out", type=Path, required=name != "tune", help="new output directory")
        if name in ("intersect", "scatter", "project", "gather"):
            sub.add_argument("--fai", type=Path, required=True)
        if name == "intersect":
            sub.add_argument("left", type=Path)
            sub.add_argument("right", type=Path)
        if name == "project":
            sub.add_argument("vcf", type=Path)
            sub.add_argument("--source-lock", type=Path, help="shards.json produced with scatter --vcf")
            sub.add_argument(
                "--gap",
                type=int,
                default=4096,
                help="maximum gap between adjacent targets in one indexed fetch",
            )
            sub.add_argument(
                "--max-span", type=int, default=1048576, help="maximum span when combining intervals"
            )
        if name in ("scatter", "project"):
            sub.add_argument("bed", type=Path)
        if name == "scatter":
            sub.add_argument(
                "--vcf", type=Path, help="fingerprint a shared immutable VCF once for all workers"
            )
            sub.add_argument("--shards", type=int, required=True)
        if name == "gather":
            sub.add_argument("--shards", type=Path, required=True, help="scatter output directory")
            source = sub.add_mutually_exclusive_group(required=True)
            source.add_argument("--parts", type=Path, help="parent of projected shard directories")
            source.add_argument(
                "--part-list", type=Path, nargs="+", help="exact shard paths from the workflow DAG"
            )
        if name == "profile":
            source = sub.add_mutually_exclusive_group(required=True)
            source.add_argument("--nextflow", type=Path, metavar="TRACE")
            source.add_argument("--snakemake", action="append", metavar="[RULE=]FILE_OR_DIRECTORY")
        if name in ("profile", "tune"):
            sub.add_argument("--cores", type=int, default=4)
            sub.add_argument("--memory-mib", type=int, default=4096)
            sub.add_argument("--headroom", type=float, default=1.25)
            sub.add_argument("--samples", type=int, default=1)
            sub.add_argument("--usd-per-vcpu-hour", type=float)
            sub.add_argument("--usd-per-gib-hour", type=float)
        if name == "tune":
            sub.add_argument("--engine", required=True, choices=("nextflow", "snakemake"))
            sub.add_argument("--input", type=Path, required=True)
            sub.add_argument("--baseline", default="1,0", metavar="SHARDS,GAP")
            sub.add_argument("--trial", action="append", metavar="SHARDS,GAP")
            sub.add_argument("--plan-only", action="store_true", help="price the number of workflow launches without executing any")
            sub.add_argument("--max-workflow-runs", type=int, help="limit launches including calibration and all rounds")
            sub.add_argument("--rounds", type=int, default=3)
            sub.add_argument(
                "--expected", type=Path, help="independently known, representation-preserving output VCF"
            )
            sub.add_argument("--bundle", type=Path)
            sub.add_argument("--manifest-sha256")
            sub.add_argument("--kind", choices=("small", "sv"), default="small")
            sub.add_argument(
                "--companion-query", type=Path, help="gathered callset for the other variant class"
            )
        if name == "lock":
            sub.add_argument("--preset", required=True, choices=("q100-grch38", "custom"))
            sub.add_argument("--sample", help="single VCF sample ID, fixed to HG002 for q100-grch38")
            for field in ("reference", "small-truth", "sv-truth", "small-bed", "sv-bed"):
                sub.add_argument("--" + field, type=Path, required=True)
            sub.add_argument(
                "--checksums",
                action="append",
                type=Path,
                default=[],
                help="publisher MD5 or SHA256 list; repeatable",
            )
            sub.add_argument("--stratum", action="append", default=[], metavar="NAME=BED")
            sub.add_argument("--require-class", action="append", default=[], metavar="SCOPE=CLASS",
                             help="require truth and query support for SNP, INDEL or SV in overall or a named stratum")
            sub.add_argument("--max-engine-delta", type=float, metavar="FRACTION",
                             help="also run hap.py xcmp and bound per-class precision and recall differences from vcfeval")
            for kind in ("small", "sv"):
                sub.add_argument(
                    f"--{kind}-truth-sample", help="explicit header alias for this known single-sample truth"
                )
                for metric in ("precision", "recall"):
                    sub.add_argument(f"--{kind}-min-{metric}", type=float, default=1.0)
        if name == "evaluate":
            sub.add_argument("--manifest-sha256", help="expected digest retained independently at lock time")
            for field in ("bundle", "small-query", "sv-query"):
                sub.add_argument("--" + field, type=Path, required=True)
    return p


def execute(args):
    if args.command == "intersect":
        return intervals.intersection(args.left, args.right, args.fai, args.out)
    if args.command == "scatter":
        return intervals.scatter(args.bed, args.fai, args.shards, args.out, args.vcf)
    if args.command == "project":
        return vcf.project(args.vcf, args.bed, args.fai, args.out, args.gap, args.max_span, args.source_lock)
    if args.command == "gather":
        return vcf.gather(args.shards, args.parts, args.fai, args.out, args.part_list)
    if args.command == "profile":
        return profile.profile(
            args.nextflow,
            args.snakemake,
            args.out,
            args.headroom,
            args.cores,
            args.memory_mib,
            args.usd_per_vcpu_hour,
            args.usd_per_gib_hour,
            args.samples,
        )
    if args.command == "doctor":
        from .tune import doctor
        return doctor(args)
    if args.command == "tune":
        from .tune import tune
        return tune(args)
    from . import truth

    if args.command == "lock":
        return truth.lock(args)
    return truth.evaluate(args.bundle, args.small_query, args.sv_query, args.out, args.manifest_sha256)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = {"status": "pass", **execute(args)}
    except (
        ValueError,
        OSError,
        ImportError,
        EOFError,
        KeyError,
        TypeError,
        SyntaxError,
        csv.Error,
        sqlite3.Error,
    ) as exc:
        result = {"status": "error", "detail": str(exc)}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return {"pass": 0, "different": 1, "error": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
