"""The bioopt console command. Scientific dependencies load only for their gate."""

import argparse
import csv
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import zlib

from . import anndata_gate, fixtures, proofs, table, variants
from .common import Difference


def parser():
    top = argparse.ArgumentParser(prog="bioopt", description="Compare biological outputs and verify benchmark fixtures.")
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("model", help="grouped model search, tensor gates and held-out evaluation")
    gate = commands.add_parser("gate", help="compare a reference output and a candidate")
    formats = gate.add_subparsers(dest="kind", required=True)
    for name, description in (("table", "keyed TSV or CSV"), ("anndata", "AnnData .h5ad"),
                              ("vcf", "normalized VCF records")):
        sub = formats.add_parser(name, help=description)
        sub.add_argument("expected", type=Path)
        sub.add_argument("actual", type=Path)
        if name == "table":
            sub.add_argument("--key", action="append", required=True, help="text identifier column, repeat for compound keys")
            sub.add_argument("--numeric", action="append", default=[], help="exact decimal column, repeat per column")
            sub.add_argument("--delimiter", choices=("csv", "tsv"), help="default from the expected file extension")
        if name == "vcf":
            mode = sub.add_mutually_exclusive_group(required=True)
            mode.add_argument("--reference", type=Path, help="indexed FASTA for bcftools norm")
            mode.add_argument("--pre-normalized", action="store_true", help="both inputs already use the same normalization")
    prove = commands.add_parser("prove", help="require a positive control and detect planted faults")
    cases = prove.add_subparsers(dest="kind", required=True)
    for kind in ("table", "anndata", "vcf"):
        sub = cases.add_parser(kind)
        if kind == "vcf":
            sub.add_argument("--pre-normalized", action="store_true", help="exercise the pre-normalized gate")
    fixture = commands.add_parser("fixture", help="list, fetch or verify checksum-pinned inputs")
    actions = fixture.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    fetch = actions.add_parser("fetch")
    fetch.add_argument("id")
    fetch.add_argument("--dir", type=Path, required=True, help="destination or existing fixture cache")
    fetch.add_argument("--source", type=Path, help="import a local copy")
    verify = actions.add_parser("verify")
    verify.add_argument("id")
    verify.add_argument("path", type=Path)
    return top


def execute(args):
    if args.command == "fixture":
        if args.action == "list":
            return {"fixtures": fixtures.catalog()}
        if args.action == "fetch":
            return fixtures.fetch(args.id, args.dir, args.source)
        return fixtures.verified(args.id, args.path)
    if args.command == "prove":
        return proofs.prove(args.kind, getattr(args, "pre_normalized", False))
    if args.kind == "table":
        return table.compare(args.expected, args.actual, args.key, args.numeric, args.delimiter)
    if args.kind == "anndata":
        return anndata_gate.compare(args.expected, args.actual)
    return variants.compare(args.expected, args.actual, args.reference, args.pre_normalized)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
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
        code = 0
    except Difference as exc:
        result, code = {"status": "different", "detail": str(exc)}, 1
    except (ValueError, OSError, EOFError, csv.Error, sqlite3.Error, zlib.error) as exc:
        result, code = {"status": "error", "detail": str(exc)}, 2
    print(json.dumps(result))
    return code
