"""Evaluate single-sample small variants or SVs against a truth set on confident regions."""

import csv
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile

from .common import GZIP_SUFFIXES, open_text
from .variants import read_header


class NoEvaluableVariants(ValueError):
    """The chosen region contains no truth or query calls scored by this engine."""


def run_tool(argv):
    with TemporaryFile() as log:
        process = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT)
        log.seek(max(0, log.tell() - 8192))
        output = log.read().decode("utf-8", errors="replace")
    if process.returncode:
        raise ValueError(f"{Path(argv[0]).name} exited {process.returncode}: {output[-2000:]}")
    return output


def sample_name(path):
    if not any(Path(str(path) + ext).is_file() for ext in (".tbi", ".csi")):
        raise ValueError(f"indexed, BGZF-compressed VCF required: {path}")
    with open_text(path) as stream:
        _, header = read_header(stream, path)
    if len(header) != 10:
        raise ValueError(f"select one sample in {path} before benchmarking")
    return header[-1]


def counts_summary(truth_tp, fn, query_tp, fp):
    counts = [int(v) for v in (truth_tp, fn, query_tp, fp)]
    if min(counts) < 0:
        raise ValueError("invalid negative benchmark count")
    truth_tp, fn, query_tp, fp = counts
    if not any(counts):
        return None
    return {"truth_tp": truth_tp, "fn": fn, "query_tp": query_tp, "fp": fp,
            "precision": query_tp / (query_tp + fp) if query_tp + fp else 0.0,
            "recall": truth_tp / (truth_tp + fn) if truth_tp + fn else 0.0}


def docker_command():
    cmd = ["docker", "run", "--rm", "--network", "none", "--pull", "never", "-e", "HOME=/tmp"]
    if hasattr(os, "getuid"):
        cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
    return cmd


@lru_cache(maxsize=16)
def image_banner(image, executable, version_flag):
    # A content-addressed image reports the same tool version for every region.
    return run_tool([*docker_command(), image, executable, version_flag])


def command_paths(truth, query, reference, regions, tmp, engine, image, executable):
    inputs = (truth, query, reference, regions)
    if not image:
        if executable:
            raise ValueError("--container-executable requires a pinned container")
        tool = shutil.which(engine)
        if not tool:
            raise ValueError(f"install {engine} on PATH")
        return [tool], [str(p.resolve()) for p in inputs], str(tmp / "evaluation")
    if not re.fullmatch(r"[^\s@]+@sha256:[a-f0-9]{64}", image) or image.startswith("-"):
        raise ValueError("pin the container with its full image name and @sha256 digest")
    if executable and not executable.startswith("/"):
        raise ValueError("use an absolute container executable path")
    # Mount individual inputs and their indexes read-only. Only the fresh output directory is writable.
    cmd = docker_command()
    mapped = []
    for src, name in zip(inputs, ("truth.vcf.gz", "query.vcf.gz",
                                  "ref.fa.gz" if reference.suffix.lower() in GZIP_SUFFIXES else "ref.fa",
                                  "regions.bed.gz" if regions.suffix.lower() in GZIP_SUFFIXES else "regions.bed")):
        dest = "/bioopt/" + name
        mapped.append(dest)
        for suffix in ("", ".tbi", ".csi", ".fai", ".gzi"):
            host = Path(str(src.absolute()) + suffix)
            if host.is_file():
                cmd += ["-v", f"{host.resolve()}:{dest}{suffix}:ro"]
    cmd += ["-v", f"{tmp}:/bioopt/out", image, executable or engine]
    return cmd, mapped, "/bioopt/out/evaluation"


def hap_counts(row):
    fp = int(row["QUERY.FP"])
    # Older summaries include calls outside the confident regions in QUERY.TOTAL.
    tp = (int(row["QUERY.TP"]) if "QUERY.TP" in row else
          int(row["QUERY.TOTAL"]) - int(row["QUERY.UNK"]) - fp)
    return counts_summary(row["TRUTH.TP"], row["TRUTH.FN"], tp, fp)


def hap_scopes(prefix, names):
    summaries = {name: {} for name in names}
    with Path(str(prefix) + ".extended.csv").open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            scope, kind = row["Subset"], row["Type"]
            if (scope not in summaries or kind not in ("SNP", "INDEL") or row["Filter"] != "PASS"
                    or any(row[key] != "*" for key in ("Subtype", "Genotype", "QQ"))):
                continue
            if kind in summaries[scope]:
                raise ValueError(f"duplicate {kind} PASS summary for {scope}")
            summaries[scope][kind] = hap_counts(row)
    return summaries


def score_classes(classes, precision, recall):
    evaluable = {kind: counts for kind, counts in classes.items() if counts is not None}
    if not evaluable:
        return {"status": "not_evaluable", "classes": {}}
    passed = all(v["precision"] >= precision and v["recall"] >= recall for v in evaluable.values())
    return {"status": "pass" if passed else "different", "classes": evaluable}


def benchmark(truth, query, reference, regions, engine, version, min_precision, min_recall,
              container=None, executable=None, *, strata=None, gender=None, query_sample=None, hap_engine="vcfeval"):
    if not all(math.isfinite(x) and 0 <= x <= 1 for x in (min_precision, min_recall)):
        raise ValueError("precision and recall thresholds must be between 0 and 1")
    if not container and (not version or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version)):
        raise ValueError("pin a numeric engine version, for example 5.3.0")
    for f in (reference, Path(str(reference) + ".fai"), regions):
        if not f.is_file() or not f.stat().st_size:
            raise ValueError(f"missing or empty reference, index or confident regions: {f}")
    sample = sample_name(truth)
    if (query_sample or sample) != sample_name(query):
        raise ValueError("truth and candidate sample identifiers differ")
    if strata is not None and engine != "hap.py":
        raise ValueError("native stratification is available for hap.py")
    if hap_engine not in ("xcmp", "vcfeval") or engine != "hap.py" and hap_engine != "vcfeval":
        raise ValueError("invalid hap.py comparison engine")
    if gender not in (None, "male", "female"):
        raise ValueError("invalid sex chromosome setting")
    scopes = {}
    with TemporaryDirectory(prefix="bioopt-variants-") as tmp:
        prefix = Path(tmp) / "evaluation"
        cmd, paths, output = command_paths(truth, query, reference, regions, Path(tmp), engine, container, executable)
        reported = ""
        if version or engine == "truvari":
            flag = "--version" if engine == "hap.py" else "version"
            reported = image_banner(container, executable or engine, flag) if container else run_tool([*cmd, flag])
        banner = re.search(r"(?im)^\s*(?:hap\.py|truvari)\s+(?:v|version\s+)?(\d+(?:\.\d+){1,3})(?![.\w-])", reported)
        actual = banner[1] if banner else None
        if version is not None and actual != version:
            raise ValueError(f"{engine} version mismatch, required {version}, reported {reported.strip()[:200]}")
        if engine == "truvari" and (not actual or actual.split(".")[0] != "5"):
            raise ValueError("this structural-variant adapter supports Truvari 5.x")
        truth_arg, query_arg, fasta_arg, bed_arg = paths
        if engine == "hap.py":
            options = ["--gender", gender] if gender else []
            if strata is not None:
                # A native subset restricts both truth and query counts after haplotype matching.
                # The -f option alone only marks the FP confidence region.
                options += ["--stratification-region", "BIOOPT_CONFIDENT:" + bed_arg]
                for i, (name, bed) in enumerate(strata.items()):
                    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or name == "BIOOPT_CONFIDENT":
                        raise ValueError("invalid hap.py stratification label")
                    local = Path(tmp) / f"stratum-{i}.bed"
                    shutil.copyfile(bed, local)
                    mapped = "/bioopt/out/" + local.name if container else str(local)
                    options += ["--stratification-region", f"{name}:{mapped}"]
            run_tool([*cmd, truth_arg, query_arg, "-r", fasta_arg, "-f", bed_arg,
                      "--engine", hap_engine, "--threads", "1", *options, "-o", output])
            by_type = {}
            reported_classes = set()
            with Path(str(prefix) + ".summary.csv").open(newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    kind = row["Type"]
                    if kind not in ("SNP", "INDEL"):
                        continue
                    reported_classes.add(kind)
                    if row["Filter"] == "PASS":
                        if kind in by_type:
                            raise ValueError(f"duplicate {kind} PASS summary")
                        by_type[kind] = hap_counts(row)
            if by_type.keys() != reported_classes:
                raise ValueError("incomplete hap.py PASS statistics for reported variant classes")
            if strata is not None:
                raw_scopes = hap_scopes(prefix, ["BIOOPT_CONFIDENT", *strata])
                by_type = raw_scopes.pop("BIOOPT_CONFIDENT")
                scopes = {name: score_classes(classes, min_precision, min_recall)
                          for name, classes in raw_scopes.items()}
        else:
            run_tool([*cmd, "bench", "-b", truth_arg, "-c", query_arg, "-f", fasta_arg,
                      "--includebed", bed_arg, "--passonly", "--pick", "single", "-o", output])
            raw = json.loads((prefix / "summary.json").read_text(encoding="utf-8"))
            # A matching SV with the wrong genotype is both a missed truth and a false call.
            by_type = {"SV": counts_summary(raw["TP-base_TP-gt"], raw["FN"] + raw["TP-base_FP-gt"],
                                            raw["TP-comp_TP-gt"], raw["FP"] + raw["TP-comp_FP-gt"])}
    overall = score_classes(by_type, min_precision, min_recall)
    if overall["status"] == "not_evaluable":
        raise NoEvaluableVariants("no evaluable PASS variants within the confident regions")
    passed = overall["status"] == "pass" and all(x["status"] == "pass" for x in scopes.values())
    return {"status": "pass" if passed else "different", "engine": engine, "version": actual, "container": container,
            **({"comparison_engine": hap_engine} if engine == "hap.py" else {}),
            "sample": sample, "filter": "PASS", "reference": str(reference), "regions": str(regions),
            "min_precision": min_precision, "min_recall": min_recall, "classes": overall["classes"],
            **({"strata": scopes} if strata is not None else {})}
