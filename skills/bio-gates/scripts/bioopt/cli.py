"""The bioopt console command. Scientific dependencies load only for their gate."""

import argparse
import csv
from decimal import DecimalException
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import zlib
from zipfile import BadZipFile

from . import anndata_gate, fixtures, proofs, table, variants
from .common import Difference, EDGE_CASES


def parser():
    top = argparse.ArgumentParser(prog="bioopt", description="Compare biological outputs and verify benchmark fixtures.")
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("model", help="grouped model search, tensor gates and held-out evaluation")
    commands.add_parser("pipeline", help="genome kernels, workflow profiles and locked variant truth gates")
    commands.add_parser("measure", help="measure a benchmark's runtime, memory and I/O costs")
    audit = commands.add_parser("audit", help="inspect scientific metrics on a frozen cohort")
    cluster = audit.add_subparsers(dest="kind", required=True).add_parser("clusters", help="audit cell-type recovery")
    cluster.add_argument("expected", type=Path)
    cluster.add_argument("actual", type=Path)
    cluster.add_argument("--config", type=Path, required=True)
    gate = commands.add_parser("gate", help="compare a reference output and a candidate")
    formats = gate.add_subparsers(dest="kind", required=True)
    edge = formats.add_parser("edge-suite", help="require the frozen tracking cases on candidate outputs")
    edge.add_argument("expected", type=Path, help="frozen edge-suite directory")
    edge.add_argument("actual", type=Path, help="directory of measured candidate outputs")
    edge.add_argument("--case", choices=EDGE_CASES, action="append", help="check only the named case, repeatable")
    for name, description in (("table", "keyed TSV or CSV"), ("anndata", "AnnData .h5ad"),
                              ("vcf", "normalized VCF records"), ("variant-truth", "benchmark small variants or SVs on confident regions"),
                              ("parquet", "logical Parquet or Arrow rows"),
                              ("arrow", "Arrow IPC file or stream"), ("spatialdata", "local SpatialData Zarr stores"),
                              ("integration", "assess batch mixing and cell-type preservation on a frozen cohort"),
                              ("stochastic", "paired-seed confidence bounds for clusters, embeddings and spatial domains")):
        sub = formats.add_parser(name, help=description)
        sub.add_argument("expected", type=Path)
        sub.add_argument("actual", type=Path)
        if name == "variant-truth":
            sub.add_argument("--engine", choices=("hap.py", "truvari"), required=True)
            pin = sub.add_mutually_exclusive_group(required=True)
            pin.add_argument("--engine-version", help="pinned version of the evaluator on PATH")
            pin.add_argument("--container", help="locally installed evaluator image pinned by @sha256 digest")
            sub.add_argument("--container-executable", help="absolute evaluator path inside the pinned image")
            sub.add_argument("--reference", required=True, type=Path, help="indexed reference FASTA")
            sub.add_argument("--regions", required=True, type=Path, help="truth set confident regions (BED)")
            sub.add_argument("--min-precision", type=float, default=1.0)
            sub.add_argument("--min-recall", type=float, default=1.0)
        if name == "anndata":
            sub.add_argument("--mode", choices=("strict", "semantic"), default="strict")
            sub.add_argument("--config", type=Path)
        if name == "integration":
            sub.add_argument("--config", type=Path, required=True, help="frozen annotations and per-stratum thresholds")
        if name == "stochastic":
            sub.add_argument("--config", type=Path, required=True, help="frozen metrics, thresholds, graph and seeds")
        if name == "table":
            sub.add_argument("--atol", default="0")
            sub.add_argument("--rtol", default="0")
            sub.add_argument("--allow-nonfinite", action="store_true", help="accept signed infinity and case-insensitive NaN")
            sub.add_argument("--correlation-column")
            sub.add_argument("--min-correlation", type=float)
            sub.add_argument("--fdr-column")
            sub.add_argument("--fdr-threshold", default="0.05")
            sub.add_argument("--min-jaccard", type=float)
            sub.add_argument("--key", action="append", required=True, help="text identifier column, repeat for compound keys")
            sub.add_argument("--numeric", action="append", default=[], help="exact decimal column, repeat per column")
            sub.add_argument("--delimiter", choices=("csv", "tsv"), help="default from the expected file extension")
        if name == "vcf":
            sub.add_argument("--mode", choices=("strict", "semantic"), default="strict")
            sub.add_argument("--atomize", action="store_true")
            sub.add_argument("--normalizer", choices=("auto", "wsl"), default="auto")
            mode = sub.add_mutually_exclusive_group(required=True)
            mode.add_argument("--reference", type=Path, help="indexed FASTA for bcftools norm")
            mode.add_argument("--pre-normalized", action="store_true", help="both inputs already use the same normalization")
    prove = commands.add_parser("prove", help="require a positive control and detect planted faults")
    cases = prove.add_subparsers(dest="kind", required=True)
    for kind in ("table", "anndata", "vcf", "parquet", "arrow", "spatialdata", "stochastic", "integration", "edge-suite"):
        sub = cases.add_parser(kind)
        if kind == "vcf":
            sub.add_argument("--pre-normalized", action="store_true", help="exercise the pre-normalized gate")
    fixture = commands.add_parser("fixture", help="list, fetch or verify checksum-pinned inputs")
    actions = fixture.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("edge-suite", help="materialize held-out inputs and planted faults").add_argument("--dir", type=Path, required=True)
    fetch = actions.add_parser("fetch")
    fetch.add_argument("id")
    fetch.add_argument("--dir", type=Path, required=True, help="destination or existing fixture cache")
    fetch.add_argument("--source", type=Path, help="import a local copy")
    verify = actions.add_parser("verify")
    verify.add_argument("id")
    verify.add_argument("path", type=Path)
    return top


def execute(args):
    if args.command == "audit":
        from . import cluster_audit
        return cluster_audit.compare(args.expected, args.actual, args.config)
    if getattr(args, "action", None) == "edge-suite" or getattr(args, "kind", None) == "edge-suite":
        from . import edge_suite
        if args.command == "fixture":
            return edge_suite.create(args.dir)
        if args.command == "prove":
            return edge_suite.prove()
        return edge_suite.check(args.expected, args.actual, args.case or EDGE_CASES)
    if args.command == "fixture":
        if args.action == "list":
            return {"fixtures": fixtures.catalog()}
        if args.action == "fetch":
            return fixtures.fetch(args.id, args.dir, args.source)
        return fixtures.verified(args.id, args.path)
    if args.command == "prove":
        return proofs.prove(args.kind, getattr(args, "pre_normalized", False))
    if args.kind == "integration":
        from . import integration
        return integration.compare(args.expected, args.actual, args.config)
    if args.kind == "stochastic":
        from . import stochastic
        return stochastic.compare(args.expected, args.actual, args.config)
    if args.kind == "variant-truth":
        from .variant_benchmark import benchmark
        return benchmark(args.expected, args.actual, args.reference, args.regions, args.engine, args.engine_version,
                         args.min_precision, args.min_recall, args.container, args.container_executable)
    if args.kind in ("parquet", "arrow"):
        from . import columnar
        return columnar.compare(args.expected, args.actual)
    if args.kind == "spatialdata":
        from . import spatial_store
        return spatial_store.compare(args.expected, args.actual)
    if args.kind == "table":
        return table.compare(args.expected, args.actual, args.key, args.numeric, args.delimiter,
                             atol=args.atol, rtol=args.rtol, allow_nonfinite=args.allow_nonfinite,
                             correlation_column=args.correlation_column, min_correlation=args.min_correlation,
                             fdr_column=args.fdr_column, fdr_threshold=args.fdr_threshold, min_jaccard=args.min_jaccard)
    if args.kind == "anndata":
        return anndata_gate.compare(args.expected, args.actual, args.mode, args.config)
    return variants.compare(args.expected, args.actual, args.reference, args.pre_normalized, mode=args.mode,
                            atomize=args.atomize, normalizer=args.normalizer)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["measure"]:
        sibling = Path(__file__).resolve().parents[3] / "auto-optimize/scripts/autoopt_resources.py"
        if not sibling.is_file():
            try:
                from auto_optimize.cli import bundled_root
                sibling = Path(bundled_root()) / "auto-optimize/scripts/autoopt_resources.py"
            except ImportError:
                print(json.dumps({"status": "error", "detail": "install the auto-optimize skill or the BioOpt package"}))
                return 2
        return subprocess.call([sys.executable, str(sibling), *argv[1:]])
    if argv[:1] == ["pipeline"]:
        try:
            from bioopt_pipeline.cli import main as pipeline_main
        except ModuleNotFoundError as exc:
            if exc.name != "bioopt_pipeline":
                raise
            sibling = Path(__file__).resolve().parents[3] / "pipeline-optimize/scripts/pipeline_opt.py"
            if sibling.is_file():
                return subprocess.call([sys.executable, str(sibling), *argv[1:]])
            print(json.dumps({"status": "error", "detail": "install the pipeline-optimize skill or the BioOpt package"}))
            return 2
        return pipeline_main(argv[1:])
    if argv[:1] == ["model"]:
        try:
            from bioopt_model.cli import main as model_main
        except ModuleNotFoundError as exc:
            if exc.name != "bioopt_model":
                raise
            sibling = Path(__file__).resolve().parents[3] / "model-optimize/scripts/model_opt.py"
            if sibling.is_file():
                return subprocess.call([sys.executable, str(sibling), *argv[1:]])
            print(json.dumps({"status": "error", "detail": "install the model-optimize skill or the BioOpt package"}))
            return 2
        return model_main(argv[1:])
    args = parser().parse_args(argv)
    try:
        result = {"status": "pass", **execute(args)}
        code = int(result["status"] == "different")
    except Difference as exc:
        result, code = {"status": "different", "detail": str(exc)}, 1
    except (ValueError, TypeError, NotImplementedError, OSError, EOFError, KeyError, ImportError,
            BadZipFile, csv.Error, sqlite3.Error, zlib.error, DecimalException) as exc:
        result, code = {"status": "error", "detail": str(exc)}, 2
    print(json.dumps(result))
    return code
