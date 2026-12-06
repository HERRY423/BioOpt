"""CLI for grouped deep-learning studies and framework-independent prediction gates."""

import argparse
import csv
import json
from pathlib import Path
import sqlite3

from . import data


def parser():
    top = argparse.ArgumentParser(prog="bioopt model", description="Select and evaluate models on independent biological groups.")
    actions = top.add_subparsers(dest="action", required=True)
    split = actions.add_parser("split", help="write disjoint train, validation and test tables")
    split.add_argument("table", type=Path)
    split.add_argument("--id", required=True, help="unique sample ID column")
    split.add_argument("--group", required=True, help="subject, chromosome or precomputed cluster column")
    split.add_argument("--validation-group", action="append", default=[])
    split.add_argument("--test-group", action="append", default=[])
    split.add_argument("--block-by", action="append", default=[], help="keep groups linked by this cluster column together")
    split.add_argument("--stratify", help="balance group sizes and cover each categorical level in every fold")
    split.add_argument("--seed", type=int, default=17)
    split.add_argument("--out", required=True, type=Path)
    search = actions.add_parser("search", help="train MLP candidates and benchmark eligible inference profiles")
    search.add_argument("--config", required=True, type=Path)
    search.add_argument("--split", required=True, type=Path)
    search.add_argument("--out", required=True, type=Path)
    final = actions.add_parser("finalize", help="evaluate the frozen selection once on its sealed test fold")
    predict = actions.add_parser("predict", help="export predictions for development or new samples")
    for sub in (final, predict):
        sub.add_argument("--study", required=True, type=Path)
        sub.add_argument("--split", type=Path, help="location of a moved split directory including its receipt")
    predict.add_argument("table", type=Path)
    predict.add_argument("--out", required=True, type=Path)
    compare = actions.add_parser("compare", help="compare prediction tensors by sample ID")
    compare.add_argument("expected", type=Path)
    compare.add_argument("actual", type=Path)
    compare.add_argument("--metric", choices=("auroc", "pearson"))
    compare.add_argument("--targets", type=Path, help="independently frozen NPZ containing observed targets")
    compare.add_argument("--max-drop", type=float)
    compare.add_argument("--unit", choices=("sample", "group"), default="sample")
    compare.add_argument("--prediction-space", choices=("logits", "probability"), default="logits")
    for name in ("rmse", "brier", "ece", "average-precision"):
        compare.add_argument("--max-" + name + ("-drop" if name == "average-precision" else "-increase"),
                             type=float, dest="limit_" + name.replace("-", "_"))
    response = actions.add_parser("response", help="check matched-control deltas per condition on a frozen responsive gene panel")
    response.add_argument("expected", type=Path)
    response.add_argument("actual", type=Path)
    for name in ("targets", "controls", "panel"):
        response.add_argument("--" + name, type=Path, required=True)
    return top


def execute(args):
    if args.action == "split":
        manifest = data.split(args.table, args.out, args.id, args.group, args.seed, args.validation_group, args.test_group, args.stratify, args.block_by)
        return {"split": str(args.out.resolve()), "folds": {k: {"samples": v["rows"], "groups": len(v["groups"])}
                                                            for k, v in manifest["folds"].items()}}
    if args.action == "response":
        from .response import compare_response
        return compare_response(args.expected, args.actual, args.targets, args.controls, args.panel)
    if args.action == "compare":
        from .metrics import compare
        result = compare(args.expected, args.actual, args.targets, args.metric, args.max_drop, args.unit,
                         {k[6:]: v for k, v in vars(args).items() if k.startswith("limit_") and v is not None},
                         args.prediction_space)
        return {"status": "pass" if result["passed"] else "different", **result}
    from . import study
    if args.action == "search":
        return study.search(args.split, args.config, args.out)
    if args.action == "predict":
        return study.export_predictions(args.study, args.table, args.out, args.split)
    return study.finalize(args.study, args.split)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = {"status": "pass", **execute(args)}
    except ImportError as exc:
        result = {"status": "error", "detail": f"{args.action} requires {exc.name} in this interpreter"}
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, csv.Error, sqlite3.Error) as exc:
        result = {"status": "error", "detail": str(exc)}
    print(json.dumps(result, allow_nan=False))
    return {"pass": 0, "different": 1, "error": 2}[result["status"]]
