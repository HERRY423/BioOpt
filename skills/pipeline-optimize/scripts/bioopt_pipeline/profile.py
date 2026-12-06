"""Read Nextflow traces and Snakemake benchmark files and propose runnable trial settings."""

import ast
import csv
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from .files import dump, new_directory

MIB = 1024**2
EMPTY = ("", "-", "NA", "N/A", None)


def value(raw):
    if raw in EMPTY:
        return None
    n = float(raw)
    if not math.isfinite(n) or n < 0:
        raise ValueError(f"invalid nonnegative measurement: {raw!r}")
    return n


def quantity(raw, units, default):
    if raw in EMPTY:
        return None
    s = str(raw).strip()
    if re.fullmatch(r"[\d.]+", s):
        return value(s) * default
    fields = re.findall(r"([\d.]+)\s*([a-zA-Zµ]+)", s)
    if (
        not fields
        or "".join(n + u for n, u in fields) != "".join(s.split())
        or any(u.lower() not in units for _, u in fields)
    ):
        raise ValueError(f"invalid trace units: {raw}")
    return sum(value(n) * units[u.lower()] for n, u in fields)


def seconds(raw):
    return quantity(raw, {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}, 0.001)


def size(raw):
    units = {
        unit: 1024**i
        for i, names in enumerate([("b",), ("kb", "kib"), ("mb", "mib"), ("gb", "gib"), ("tb", "tib")])
        for unit in names
    }
    n = quantity(raw, units, 1)
    return round(n) if n is not None else None


def product(a, b):
    return a * b if a is not None and b is not None else None


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        if path.suffix == ".jsonl":
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError(f"{path}: expected one benchmark object per line")
                    yield row
        else:
            reader = csv.DictReader(f, delimiter="\t")
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValueError(f"{path}: invalid TSV header")
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError(f"{path}:{reader.line_num}: wrong number of TSV fields")
                yield row


def nextflow(path):
    for row in rows(path):
        if "realtime" not in row and "duration" not in row:
            raise ValueError("trace needs realtime or duration")
        process = row.get("process")
        name = row.get("name") if process in EMPTY else process
        if name in EMPTY:
            raise ValueError("trace needs process or name")
        name = re.sub(r"\s+\(.*\)$", "", name) if process in EMPTY else name
        status = row["status"].upper()
        attempt = int(row["attempt"]) if row.get("attempt") not in EMPTY else 1
        if attempt < 1:
            raise ValueError("attempt numbers must be positive")
        runtime = seconds(row.get("realtime"))
        cpu = value(str(row.get("%cpu", "-")).rstrip("%"))
        yield (
            name,
            status,
            {
                "seconds": runtime,
                "duration_seconds": seconds(row.get("duration")),
                "peak_rss": size(row.get("peak_rss")),
                "read_bytes": size(row.get("read_bytes")),
                "write_bytes": size(row.get("write_bytes")),
                "rchar": size(row.get("rchar")),
                "wchar": size(row.get("wchar")),
                "cpu_seconds": product(runtime, product(cpu, 0.01)),
                "cpus": value(row.get("cpus")),
                "memory_bytes": size(row.get("memory")),
                "repeats": 1,
                "attempt": attempt,
            },
        )


def snakemake(inputs):
    seen = set()
    for item in inputs:
        declared, sep, filename = item.partition("=")
        path = Path(filename if sep else item)
        files = (
            sorted(p for p in path.rglob("*") if p.suffix in (".tsv", ".jsonl")) if path.is_dir() else [path]
        )
        if not files:
            raise ValueError(f"no benchmarks in {path}")
        for file in files:
            if file.resolve() in seen:
                raise ValueError(f"benchmark supplied twice: {file}")
            seen.add(file.resolve())
            repeats = []
            names = set()
            for row in rows(file):
                name = row.get("rule_name")
                if isinstance(name, (list, tuple)) or isinstance(name, str) and name.startswith("("):
                    parsed = ast.literal_eval(name) if isinstance(name, str) else name
                    if len(parsed) != 1:
                        raise ValueError("invalid extended benchmark rule")
                    name = parsed[0]
                if name and sep and name != declared:
                    raise ValueError(f"{file}: rule name differs from {declared}")
                name = name or (
                    declared if sep else file.parent.name if path.is_dir() and file.parent != path else None
                )
                if not name:
                    raise ValueError(f"use RULE=FILE for benchmark without a rule name: {file}")
                names.add(name)
                limits = row.get("resources") or {}
                if isinstance(limits, str):
                    limits = ast.literal_eval(limits) if limits not in EMPTY else {}
                memory = (
                    product(value(limits["mem_mb"]), 10**6)
                    if "mem_mb" in limits
                    else product(value(limits.get("mem_mib")), MIB)
                )
                repeats.append(
                    {
                        "seconds": value(row["s"]),
                        "duration_seconds": None,
                        "peak_rss": product(value(row.get("max_rss")), MIB),
                        "read_bytes": product(value(row.get("io_in")), MIB),
                        "write_bytes": product(value(row.get("io_out")), MIB),
                        "rchar": None,
                        "wchar": None,
                        "cpu_seconds": value(row.get("cpu_time")),
                        "cpus": value(row.get("threads")),
                        "memory_bytes": memory,
                    }
                )
            if len(names) != 1 or not repeats:
                raise ValueError(f"{file}: expected repeated measurements of one rule job")
            job = {}
            for key in repeats[0]:
                vals = [r[key] for r in repeats]
                job[key] = None if None in vals else max(vals) if key == "peak_rss" else median(vals)
            yield names.pop(), "COMPLETED", {**job, "repeats": len(repeats)}


def complete(jobs, key, aggregate=sum):
    vals = [r[key] for r in jobs]
    return aggregate(vals) if vals and None not in vals else None


def profile(trace, benchmarks, out, headroom, cores, memory_mib, cpu_price, gib_price, samples):
    if not math.isfinite(headroom) or headroom < 1 or min(cores, memory_mib, samples) < 1:
        raise ValueError("headroom must be >= 1 and budgets and sample count positive")
    if any(not math.isfinite(p) or p < 0 for p in (cpu_price, gib_price) if p is not None):
        raise ValueError("compute prices must be finite and nonnegative")
    engine = "nextflow" if trace else "snakemake"
    groups = defaultdict(list)
    for name, status, job in nextflow(trace) if trace else snakemake(benchmarks):
        groups[name].append((status, job))
    if not groups:
        raise ValueError("no task records")
    processes = []
    config = [f"executor.cpus = {cores}", f"executor.memory = {memory_mib}.MB"]
    resource_rules, thread_rules = {}, {}
    cost = 0 if cpu_price is not None or gib_price is not None else None
    for name, attempts in groups.items():
        states = Counter(s for s, _ in attempts)
        jobs = [r for s, r in attempts if s == "COMPLETED"]
        failed = [r for s, r in attempts if s not in ("COMPLETED", "CACHED", "STORED")]
        retries = sum(j.get("attempt", 1) > 1 for j in jobs)
        metrics = {
            key: complete(jobs, key, max if key == "peak_rss" else sum)
            for key in ("seconds", "peak_rss", "read_bytes", "write_bytes", "rchar", "wchar", "cpu_seconds")
        }
        entry = {
            "process": name,
            "states": dict(states),
            "completed_jobs": len(jobs),
            "successful_retries": retries,
            "measurements": sum(r["repeats"] for r in jobs),
            "failed_task_seconds": complete(failed, "seconds") if failed else 0,
            **metrics,
            "duration_sum_seconds": complete(jobs, "duration_seconds"),
            "max_requested_cpus": complete(jobs, "cpus", max),
            "max_requested_memory_bytes": complete(jobs, "memory_bytes", max),
            "trial": {},
        }
        # Ignore cached task timings. Never size a process from an incomplete or failed execution.
        trial = entry["trial"]
        if jobs and not failed and not retries and re.fullmatch(r"[A-Za-z_]\w*(?::[A-Za-z_]\w*)*", name):
            if metrics["peak_rss"] and metrics["peak_rss"] > 0:
                mib = max(1, math.ceil(headroom * metrics["peak_rss"] / MIB))
                if mib <= memory_mib:
                    trial["memory_mib"] = mib
                else:
                    entry["memory_over_budget"] = True
            if all(j["seconds"] and j["cpu_seconds"] and j["cpus"] for j in jobs):
                demand = math.ceil(headroom * max(j["cpu_seconds"] / j["seconds"] for j in jobs))
                # A smaller CPU reservation is a trial. Increasing threads needs an independent scaling experiment.
                trial["cpus"] = max(1, min(cores, demand, int(max(j["cpus"] for j in jobs))))
            if entry.get("memory_over_budget"):
                trial.clear()
        if trial:
            if engine == "nextflow":
                config += ["process {", f"    withName: '{name}' {{"]
                if "memory_mib" in trial:
                    config.append(f"        memory = {trial['memory_mib']}.MB")
                if "cpus" in trial:
                    config.append(f"        cpus = {trial['cpus']}")
                config += ["    }", "}"]
            else:
                if "memory_mib" in trial:
                    resource_rules[name] = {"mem_mb": math.ceil(trial["memory_mib"] * MIB / 10**6)}
                if "cpus" in trial:
                    thread_rules[name] = trial["cpus"]
        if retries and not failed:
            cost = None  # No execution measurements for the original failed attempts.
        if cost is not None:
            for job in jobs + failed:
                # Costs are estimated per logical pass, with failed attempts included.
                wall = job["seconds"]
                if (
                    wall is None
                    or cpu_price is not None
                    and job["cpus"] is None
                    or gib_price is not None
                    and job["memory_bytes"] is None
                ):
                    cost = None
                    break
                cost += (
                    wall
                    / 3600
                    * (
                        (cpu_price or 0) * (job["cpus"] or 0)
                        + (gib_price or 0) * (job["memory_bytes"] or 0) / 2**30
                    )
                )
        processes.append(entry)
    processes.sort(key=lambda e: (e["seconds"] is None, -(e["seconds"] or 0), e["process"]))
    result = {
        "schema": 1,
        "engine": engine,
        "processes": processes,
        "estimated_compute_usd_per_sample": None if cost is None else cost / samples,
        "rates": {"usd_per_vcpu_hour": cpu_price, "usd_per_gib_hour": gib_price},
        "samples": samples,
    }
    with new_directory(out) as staged:
        dump(staged / "profile.json", result)
        if engine == "nextflow":
            (staged / "trial.config").write_text("\n".join(config) + "\n", encoding="utf-8")
        else:
            # JSON is a YAML subset accepted by Snakemake profiles.
            settings = {"cores": cores, "resources": {"mem_mb": math.floor(memory_mib * MIB / 10**6)}}
            # Empty mappings become CLI options without their required rule arguments.
            if resource_rules:
                settings["set-resources"] = resource_rules
            if thread_rules:
                settings["set-threads"] = thread_rules
            dump(staged / "config.yaml", settings)
    return result
