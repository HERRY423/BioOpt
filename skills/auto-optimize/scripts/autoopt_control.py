
"""Configuration, run lifecycle and usage records."""
from autoopt_files import stream_hash
import autoopt_equivalence as equivalence
import csv
import hashlib
import json
import math
import os
import platform
import re
import shutil
import statistics
from collections import defaultdict
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def numbers(value, minimum):
    return type(value) in (int, float) and math.isfinite(value) and value >= minimum


def arguments(value):
    return isinstance(value, list) and bool(value) and all(isinstance(x, str) and x for x in value)


def validate(spec, error):
    if "equivalence" in spec:
        equivalence.validate(spec, arguments, error)
    observers = spec.setdefault("observe", [])
    if (not isinstance(observers, list)
            or not all(isinstance(name, str) and name.strip() for name in observers)
            or len(set(observers)) != len(observers) or spec["metric"] in observers):
        raise error("observe must contain unique metric names distinct from the objective")
    for key in ("checks", "heldout_checks"):
        checks = spec.setdefault(key, {})
        if (not isinstance(checks, dict)
                or not all(re.fullmatch(r"[A-Za-z0-9_-]+", name) and arguments(argv)
                           for name, argv in checks.items())
                or len({name.casefold() for name in checks}) != len(checks)):
            raise error(f"{key} must map distinct simple names to executable argument arrays")
    for name in ("profile", "launcher", "heldout", "heldout_gate"):
        if name in spec and not arguments(spec[name]):
            raise error(f"{name} must be a nonempty executable argument array")
    if "heldout_gate" in spec and "heldout" not in spec:
        raise error("heldout_gate requires a heldout benchmark")
    alpha = spec.setdefault("confirmation_alpha", 0.05)
    if type(alpha) not in (float, int) or not 0 < alpha < 1:
        raise error("confirmation_alpha must lie strictly between zero and one")
    if "confirmation_seeds" in spec:
        seeds = spec["confirmation_seeds"]
        if (not isinstance(seeds, list) or not seeds or any(type(v) is not int for v in seeds)
                or len(set(seeds)) != len(seeds) or set(seeds).intersection(spec["seeds"])):
            raise error("confirmation_seeds must be distinct integers disjoint from search seeds")
    for name in ("max_hours", "max_stages", "max_reported_tokens"):
        if name in spec:
            validate_setting(name, spec[name], error)
    for key in ("gate_each_seed", "monitor_gpu"):
        if type(spec.setdefault(key, False)) is not bool:
            raise error(f"{key} must be a boolean")


LIMITS = {"max_trials", "max_hours", "max_stages", "max_reported_tokens", "timeout_seconds", "min_gain_pct", "noise_multiplier"}


def settings(spec):
    result = {key: value for key, value in spec.items() if key in LIMITS | {
        "metric", "direction", "observe", "resources", "confirmation_alpha", "confirmation_basis", "confirmation_test"}}
    if "seeds" in spec:
        result["confirmation_seeds"] = confirmation_seeds(spec)
    result["heldout_required"] = "heldout" in spec
    result["heldout_checks"] = sorted(spec.get("heldout_checks", {}))
    if "equivalence" in spec:
        rule = spec["equivalence"]
        if rule["mode"] == "exact":
            result["equivalence"] = {"mode": "exact", "outputs": sorted(rule["outputs"])}
            if "heldout_outputs" in rule:
                result["equivalence"]["heldout_outputs"] = sorted(rule["heldout_outputs"])
        else:
            result["equivalence"] = rule
            result["verification_schedule"] = equivalence.check_schedule(spec, result["confirmation_seeds"])
    return result


def validate_setting(key, value, error):
    if key in {"max_stages", "max_trials", "max_reported_tokens"}:
        valid = type(value) is int and value >= 1
    elif key == "max_hours":
        valid = numbers(value, 0) and value > 0
    else:
        valid = numbers(value, 1 if key == "timeout_seconds" else 0)
    if not valid:
        raise error(f"Invalid value for {key}: {value}")


def check_budget(state, spec, error):
    if "max_reported_tokens" in spec:
        records = state.get("usage", [])
        if not records or any(r.get("input") is None or r.get("output") is None for r in records):
            raise error("The reported-token budget requires complete input and output usage records before starting a trial.")
        used = sum(r["input"] + r["output"] for r in records)
        if used >= spec["max_reported_tokens"]:
            raise error(f"The reported-token budget has been reached ({used} input and output tokens).")
    if len(state["trials"]) >= spec["max_trials"]:
        raise error("The trial budget has been reached.")
    if state.get("stage", 1) > spec.get("max_stages", math.inf):
        raise error("The number of idea stages has exceeded its budget.")
    elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(state["created_at"])
    if elapsed.total_seconds() >= spec.get("max_hours", math.inf) * 3600:
        raise error("The elapsed-hour budget has been reached.")


def sign_test(positive, negative):
    total = positive + negative
    tail = sum(math.comb(total, k) for k in range(min(positive, negative) + 1))
    return min(1.0, 2 * tail / 2**total)


def minimum_effect(by_seed, sign, pct, alpha):
    """One-sided exact sign test and order-statistic bound for paired excess in metric units."""
    excesses = []
    for seed, block in by_seed.items():
        excess = statistics.median(sign * (r["baseline"] - r["winner"]) - abs(r["baseline"]) * (pct / 100)
                                   for r in block)
        if not math.isfinite(excess):
            raise ValueError("nonfinite paired gain over the minimum")
        excesses.append({"seed": seed, "measurements": len(block), "excess": excess})
    values = sorted(item["excess"] for item in excesses)
    n = len(values)
    wins = sum(x > 0 for x in values)
    denom = 1 << n
    # Under a null median <= 0, strict exceedances have probability at most 1/2.
    # Treat ties as non-exceedances. The same binomial tail inverts to a lower bound.
    p = sum(math.comb(n, j) for j in range(n - wins + 1)) / denom
    rank, tail = 0, 0
    for j in range(n):
        tail += math.comb(n, j)
        if tail / denom > alpha:
            break
        rank = j + 1
    return {"min_gain_pct": pct, "pairs_above_minimum": wins, "ties_at_minimum": values.count(0),
            "median_excess": statistics.median(values), "lower_excess_bound": values[rank - 1] if rank else None,
            "confidence": 1 - alpha, "p_value": p, "by_seed": excesses}


def confirmation_seeds(spec, rng=None):
    if "confirmation_seeds" in spec:
        return spec["confirmation_seeds"]
    # Freeze a distinct confirmation schedule before seeing any measurements.
    import random
    rng = rng or random.Random("bioopt-confirm-v1:" + json.dumps(spec["seeds"]))
    used = set(spec["seeds"])
    chosen = []
    while len(chosen) < 2 * len(spec["seeds"]):
        seed = rng.randrange(2**32)
        if seed not in used:
            used.add(seed)
            chosen.append(seed)
    return chosen


def assess(rows, spec):
    from autoopt_resources import violations
    by_seed = defaultdict(list)
    sides = ("baseline", "winner")
    for row in rows:
        if type(row["seed"]) is not int:
            raise ValueError("invalid seed in confirmation receipt")
        for side in sides:
            measurements = [row[side], *(row["observed"][side][name] for name in spec["observe"])]
            if not all(type(v) in (int, float) and math.isfinite(v) for v in measurements):
                raise ValueError("nonfinite measurement in confirmation receipt")
        by_seed[row["seed"]].append(row)
    sign = 1 if spec["direction"] == "min" else -1
    sides_median = {side: statistics.median(statistics.median(r[side] for r in block)
                    for block in by_seed.values()) for side in sides}
    gains = [statistics.median(sign * (r["baseline"] - r["winner"]) for r in block)
             for block in by_seed.values()]
    wins, losses = sum(g > 0 for g in gains), sum(g < 0 for g in gains)
    alpha = spec.get("confirmation_alpha", 0.05)
    caps = spec.get("resources", {}).get("limits", {})
    basis = spec.get("confirmation_basis")
    # Older receipts allowed either outcome. Split alpha when reassessing that design.
    if caps and basis is None:
        alpha /= 2
    baseline, winner = (sides_median[side] for side in sides)
    minimum = abs(baseline) * spec["min_gain_pct"] / 100
    median_gain = statistics.median(gains)
    p = sign_test(wins, losses)
    result = {
        "runs": rows, "baseline_median": baseline, "winner_median": winner,
        "median_paired_gain": median_gain, "pairs_favoring_winner": wins,
        "independent_seeds": len(by_seed), "ties": len(by_seed) - wins - losses,
        "p_value": p, "alpha": alpha, "minimum_gain": minimum,
        "basis": "objective", "method": "two-sided exact sign test by seed",
        "confirmed": bool(p <= alpha and wins > losses and median_gain > 0 and median_gain >= minimum
                          and sign * (baseline - winner) >= minimum),
        "observed": {name: {side: statistics.median(statistics.median(r["observed"][side][name] for r in block)
                                for block in by_seed.values()) for side in sides} for name in spec["observe"]},
    }
    test = spec.get("confirmation_test")
    if test is not None and test != "paired_minimum":
        raise ValueError("unknown confirmation test")
    if test == "paired_minimum" and basis != "feasibility":
        effect = minimum_effect(by_seed, sign, spec["min_gain_pct"], alpha)
        result.update(minimum_effect=effect, zero_gain_p_value=p, p_value=effect["p_value"],
                      method="one-sided exact sign test of paired excess over the minimum by seed",
                      confirmed=bool(effect["p_value"] <= alpha and median_gain > 0 and median_gain >= minimum
                                     and sign * (baseline - winner) >= minimum))
    if caps:
        def failures(block, side):
            return violations({k: [r[side] if k == spec["metric"] else r["observed"][side][k]
                                   for r in block] for k in caps}, caps)
        result["resource_violations"] = {side: failures(rows, side) for side in sides}
        if basis == "feasibility" or (basis is None and result["resource_violations"]["baseline"] and not result["confirmed"]):
            differences = [int(bool(failures(block, "baseline"))) - int(bool(failures(block, "winner")))
                           for block in by_seed.values()]
            restored, regressed = differences.count(1), differences.count(-1)
            feasibility_p = sign_test(restored, regressed)
            result.update(basis="feasibility", feasibility_p_value=feasibility_p,
                          feasible_seed_wins=restored, feasible_seed_losses=regressed,
                          confirmed=restored > regressed and feasibility_p <= alpha)
        if result["resource_violations"]["winner"]:
            result["confirmed"] = False
    return result


def reviewed_record(record, settings):
    if not record:
        return {}
    if not isinstance(record, dict):
        return {"confirmed": False, "error": "Invalid confirmation receipt"}
    if not record.get("runs") and record.get("error") and record.get("confirmed") is False:
        return record
    try:
        measured = assess(record["runs"], settings)
    except (KeyError, TypeError, ValueError, IndexError):
        return {**record, "confirmed": False, "error": "Insufficient raw per-seed evidence for confirmation"}
    if record.get("confirmed") is False:
        measured["confirmed"] = False
    schedule = settings.get("confirmation_seeds")
    if schedule is not None and {r["seed"] for r in record["runs"]} != set(schedule):
        measured.update(confirmed=False, error="The receipt does not cover the frozen confirmation seeds")
    elif schedule is None:
        measured.update(confirmed=False, error="No independent confirmation schedule recorded; run a fresh confirmation")
    return {**record, **measured}


def performance_confirmed(state):
    settings = state.get("settings", {})
    reservation = state.get("confirmation")
    if reservation:
        if not isinstance(reservation, dict) or reservation.get("status") != "complete":
            return False
        winner = next((r for r in state.get("trials", []) if r["id"] == state["winner"]), {})
        design = reservation.get("design")
        if (not isinstance(design, dict) or not winner.get("commit") or design.get("candidate") != winner["commit"]
                or design.get("baseline") != state["baseline"].get("commit")
                or design.get("min_gain_pct") != settings.get("min_gain_pct")
                or design.get("confirmation_test") != settings.get("confirmation_test")):
            return False
        if "confirmation_test" in settings and (
                design.get("basis") != settings.get("confirmation_basis") or design.get("alpha") != settings.get("confirmation_alpha")
                or design.get("seeds") != settings.get("confirmation_seeds")):
            return False
    elif "confirmation_test" in settings or any(h.get("paired") for h in state.get("finish_history", [])):
        return False
    for name in settings.get("heldout_checks", []):
        verdicts = state.get("heldout_checks", {}).get(name, {})
        if any(verdicts.get(side) != "pass" for side in ("baseline", "winner")):
            return False
    return all(reviewed_record(state.get(k), settings).get("confirmed") is True
               for k in ("paired", "heldout") if k == "paired" or k in state or settings.get("heldout_required"))


def delivery_confirmed(state):
    return performance_confirmed(state) and not equivalence.pending(state)


def snapshot(paths, run, frozen, git, git_text, digest, error):
    files = {}
    seen = set()
    for raw in paths:
        path = Path(raw).absolute()
        if path.is_symlink() or not path.is_file():
            raise error(f"Pass a regular standalone file: {path}")
        path = path.resolve()
        key = path.name.casefold()
        if key in seen or key == ".git" or path.is_relative_to(run):
            raise error(f"Use unique filenames outside the run: {path}")
        if str(path) in frozen or any(str(parent) in frozen for parent in path.parents):
            raise error(f"Keep the implementation separate from frozen benchmark files: {path}")
        seen.add(key)
        files[path.name] = path
    hashes = {name: digest(path) for name, path in files.items()}
    run.mkdir(parents=True)
    store = run / "repo"
    git(run, "init", "--quiet", "--initial-branch=autoopt-base", str(store))
    # Both indexing and subsequent worktree checkouts must preserve standalone bytes.
    git(store, "config", "core.autocrlf", "false")
    for name, path in files.items():
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != hashes[name]:
            raise error(f"Source changed during initialization: {path}")
        target = store / name
        target.write_bytes(content)
        if os.name != "nt":
            shutil.copymode(path, target)
    git(store, "add", "--", *files)
    git(store, "-c", "user.name=Auto Optimize", "-c", "user.email=auto-optimize@local.invalid",
        "commit", "--quiet", "--no-gpg-sign", "-m", "Snapshot standalone inputs")
    baseline = git_text(store, "rev-parse", "HEAD")
    return {"files": {name: str(path) for name, path in files.items()}, "sha256": hashes}, baseline


def register(sub):
    doctor_cmd = sub.add_parser("doctor", help="Check executables and optional NVIDIA monitoring")
    doctor_cmd.add_argument("--gpu", action="store_true", help="Query NVIDIA hardware and utilization")
    config = sub.add_parser("config", help="Show or revise administrative settings")
    config.add_argument("--set", action="append", metavar="KEY=VALUE")
    config.add_argument("--reason")
    reopen = sub.add_parser("reopen", help="Resume trial search from an ended run")
    reopen.add_argument("--reason", required=True)
    idea = sub.add_parser("idea", help="Record an idea or start a new stage")
    idea.add_argument("text")
    idea.add_argument("--category", default="")
    idea.add_argument("--notes", default="")
    idea.add_argument("--next-stage", action="store_true")
    note = sub.add_parser("note", help="Record an observation, finding or review")
    note.add_argument("text")
    note.add_argument("--kind", choices=["finding", "review", "bug", "measurement"], default="finding")
    note.add_argument("--id")
    tokens = sub.add_parser("tokens", help="Report or record observed agent usage")
    tokens.add_argument("--record", metavar="PHASE")
    tokens.add_argument("--model")
    tokens.add_argument("--from-jsonl", metavar="CODEX_EVENTS")
    tokens.add_argument("--input", type=int)
    tokens.add_argument("--cached-input", type=int)
    tokens.add_argument("--output", type=int)
    restore = sub.add_parser("restore", help="Return or reconstruct a trial worktree")
    restore.add_argument("--id", required=True)
    prune = sub.add_parser("prune", help="Preview or remove clean, rejected worktrees")
    prune.add_argument("--yes", action="store_true")


def gpu_snapshot(executable):
    if not executable:
        return "nvidia-smi is unavailable"
    try:
        process = subprocess.run(
            [executable, "--query-gpu=index,name,utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, errors="replace", timeout=10, check=False,
        )
        if process.returncode:
            return process.stderr.strip() or f"nvidia-smi exited {process.returncode}"
        def reading(cell):
            try:
                value = float(cell)
                return value if math.isfinite(value) and value >= 0 else None
            except ValueError:
                return None
        rows = []
        for cells in csv.reader(process.stdout.splitlines(), skipinitialspace=True):
            index, name, utilization, used, total = cells
            rows.append({
                "index": int(index), "name": name,
                "utilization_pct": reading(utilization),
                "memory_used_mib": reading(used),
                "memory_total_mib": reading(total),
            })
        return rows
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return str(exc)


def hardware(phase, with_gpu):
    return {
        "phase": phase, "time": now(), "platform": sys.platform, "cpu_count": os.cpu_count(),
        "architecture": platform.machine(), "system_release": platform.release(), "python": platform.python_version(),
        "gpu": gpu_snapshot(shutil.which("nvidia-smi")) if with_gpu else "GPU monitoring was not requested",
    }


def statistical_summary(state):
    trials = len(state.get("trials", []))
    alpha = state.get("settings", {}).get("confirmation_alpha", 0.05)
    attempts = [state, *state.get("finish_history", [])]
    reserved = any(row.get("confirmation") for row in attempts)
    # Legacy measurements lack the durable pre-measurement reservation.
    legacy = any(row.get("paired") and not row.get("confirmation") for row in attempts)
    return {"exploratory_trials": trials, "nominal_alpha": alpha,
            "hypothetical_independent_uncorrected_fwer": -math.expm1(trials * math.log1p(-alpha)),
            "reserved_confirmations": int(reserved) if not legacy else None,
            "allocated_fwer_upper_bound": alpha if reserved and not legacy else None}


def evidence_scope(state):
    settings = state.get("settings", {})
    host = (state.get("hardware") or [{}])[-1]
    facts = ["BioOpt generated this record for an AI-assisted optimization workflow.",
             f"Selection considered {len(state.get('trials', []))} exploratory trials.",
             "Measured platform and architecture: " + " ".join(str(host.get(k) or "unrecorded") for k in ("platform", "architecture")) + "."]
    stats = statistical_summary(state)
    facts.append(f"If each exploratory trial were an independent unadjusted test at alpha {stats['nominal_alpha']:g}, "
                 f"the theoretical chance of at least one false positive would be {stats['hypothetical_independent_uncorrected_fwer']:.2%}.")
    if stats["allocated_fwer_upper_bound"] is not None:
        facts.append(f"The reserved fixed-schedule confirmation has a family-wise error bound of {stats['allocated_fwer_upper_bound']:.2%} under independent fair paired signs.")
    if state.get("finished"):
        outcome = "baseline retained" if state.get("winner") == "A0" else (
            "confirmed for this workload" if delivery_confirmed(state) else "exploratory candidate")
        facts.append(f"Delivery decision: {outcome}.")
    if state.get("contract_sha256"):
        facts.append(f"Frozen workload SHA-256: `{state['contract_sha256']}`.")
    paired = reviewed_record(state.get("paired"), settings)
    basis = paired.get("basis")
    p = paired.get("feasibility_p_value" if basis == "feasibility" else "p_value")
    if not paired.get("error") and basis and numbers(paired.get("alpha"), 0) and numbers(p, 0):
        facts.append(f"Paired confirmation ({paired['basis']}): p = {p:.5g}, alpha = {paired['alpha']:.5g}, "
                     f"{paired['independent_seeds']} distinct seeds.")
    if basis == "objective" and "minimum_effect" in paired:
        effect = paired["minimum_effect"]
        lower = effect["lower_excess_bound"]
        bound = f"{lower:.5g}" if lower is not None else "unbounded below"
        facts.append(f"The null hypothesis is that median excess over each pair's {effect['min_gain_pct']:g}% floor is at most zero. "
                     f"{effect['pairs_above_minimum']} of {paired['independent_seeds']} seeds exceeded it. "
                     f"The {effect['confidence']:.1%} lower bound on excess gain is {bound} in objective units.")
    if state.get("confirmation", {}).get("status") == "spent":
        facts.append("The run's independent confirmation was already spent. This selection is exploratory.")
    if state.get("confirmation", {}).get("status") == "different":
        facts.append("The selected revision failed byte-exact output comparison during confirmation.")
    if state.get("heldout"):
        ok = reviewed_record(state["heldout"], settings).get("confirmed")
        facts.append("Held-out benchmark confirmation: " + ("passed." if ok else "unconfirmed."))
    else:
        facts.append("Held-out benchmark confirmation: unrecorded.")
    checks = settings.get("heldout_checks") or []
    if checks:
        for name in checks:
            result = state.get("heldout_checks", {}).get(name, {})
            facts.append(f"Held-out case `{name}` — baseline {result.get('baseline', 'unrecorded')}, candidate {result.get('winner', 'unrecorded')}.")
    else:
        facts.append("Named held-out correctness cases: none recorded.")
    rule = settings.get("equivalence", {})
    if rule.get("mode") == "tolerant":
        waiting = equivalence.pending(state)
        facts.append("Tolerance-based equivalence. Required deployment targets: " + ", ".join(rule["targets"])
                     + ". Pending receipts: " + (", ".join(waiting) or "none") + ".")
    elif rule.get("mode") == "exact":
        facts.append("Byte-exact comparison on the benchmark machine for: " + ", ".join(rule["outputs"]) + ".")
    else:
        facts.append("Target-deployment correctness requires a separate verification receipt.")
    return facts


def doctor(args):
    tools = {name: shutil.which(name) for name in ("git", "gh", "codex", "agy", "claude", "nvidia-smi")}
    result = {"platform": sys.platform, "python": sys.version.split()[0], "programs": tools,
              "ready": sys.platform in {"win32", "linux", "darwin"} and sys.version_info >= (3, 9) and bool(tools["git"])}
    if args.gpu:
        result["gpu"] = gpu_snapshot(tools["nvidia-smi"])
    print(json.dumps(result, indent=2))
    if not result["ready"]:
        sys.exit(1)


def manage(args, run, state, spec, error):
    if args.action == "config":
        if not args.set:
            print(json.dumps(settings(spec), indent=2))
            return False
        if not args.reason or state["active"]:
            raise error("Supply --reason and score or discard any active trial before changing settings.")
        revised = {}
        for change in args.set:
            key, sep, raw = change.partition("=")
            if not sep or key not in LIMITS:
                raise error(f"Change only administrative settings: {', '.join(sorted(LIMITS))}")
            value = json.loads(raw)
            validate_setting(key, value, error)
            revised[key] = value
        before = {key: spec.get(key) for key in revised}
        state.setdefault("overrides", {}).update(revised)
        spec.update(revised)
        event = {"before": before, "after": revised}
    else:
        if not state["finished"]:
            raise error("The search is already open.")
        reports = run / "previous-finishes" / str(len(state.get("finish_history", [])) + 1)
        reports.mkdir(parents=True, exist_ok=True)
        for name in ("final", "ended.md", "ended.json", "winner.patch", "candidate.patch"):
            path = run / name
            if path.exists():
                path.rename(reports / name)
        state.setdefault("finish_history", []).append({
            "winner": state["winner"], "paired": state.pop("paired", None),
            "heldout": state.pop("heldout", None), "confirmation": state.pop("confirmation", None),
            "heldout_checks": state.pop("heldout_checks", {}),
            "deployments": state.pop("deployments", {}),
            "finished_at": state.pop("finished_at", None), "files": str(reports.relative_to(run)),
        })
        state["finished"] = False
        event = {}
    state.setdefault("changes", []).append({"action": args.action, "reason": args.reason, "time": now(), **event})
    return True


def get_entry(state, identifier, error):
    for item in (state["baseline"], *state["trials"]):
        if item["id"] == identifier:
            return item
    raise error(f"Unknown completed trial: {identifier}")


def record_usage(args, state, error):
    usage = state.get("usage", [])
    mapping = {"input": "input_tokens", "cached_input": "cached_input_tokens", "output": "output_tokens"}
    if not args.record:
        if args.from_jsonl or args.model or any(getattr(args, key) is not None for key in mapping):
            raise error("Use --record PHASE to record token usage.")
        totals = {key: sum(item[key] for item in usage if item[key] is not None)
                  if any(item[key] is not None for item in usage) else None for key in mapping}
        print(json.dumps({"totals_for_available_records": totals, "records": usage}, indent=2))
        return False

    counts = {key: getattr(args, key) for key in mapping}
    incoming = {}
    if args.from_jsonl:
        if any(value is not None for value in counts.values()):
            raise error("Use manual counts or --from-jsonl in one usage record.")
        source = Path(args.from_jsonl)
        pending = {key: [] for key in mapping}
        with source.open("rb") as stream:
            digest = stream_hash(stream)
            if any(item.get("sha256") == digest for item in usage):
                raise error("This exact Codex event log has already been imported.")
            stream.seek(0)
            for number, line in enumerate(stream, 1):
                line = line.decode("utf-8-sig" if number == 1 else "utf-8")
                if not line.strip():
                    continue
                event = json.loads(line)
                if isinstance(event, dict) and event.get("type") == "turn.completed":
                    entry = event.get("usage") or {}
                    for key, field in mapping.items():
                        value = entry.get(field)
                        if value is not None and (type(value) is not int or value < 0):
                            raise error(f"Invalid token count on JSONL line {number}: {field}")
                        pending[key].append(value)
        if not pending["input"]:
            raise error("The file has no Codex turn.completed events.")
        counts = {key: sum(values) if all(value is not None for value in values) else None
                  for key, values in pending.items()}
        incoming = {"sha256": digest, "completed_turns": len(pending["input"])}
    if any(value is not None and value < 0 for value in counts.values()):
        raise error("Token counts must be nonnegative.")
    if counts["input"] is not None and counts["cached_input"] is not None and counts["cached_input"] > counts["input"]:
        raise error("Cached input must be a subset of input.")
    state.setdefault("usage", []).append({"phase": args.record, "model": args.model, "time": now(), **counts, **incoming})
    return True


def record(args, run, state, git, git_text, require_clean, error):
    action = args.action
    if action == "idea":
        if state["finished"] or state["active"]:
            raise error("Open the run and finish any active trial before changing the idea log.")
        stage = state.get("stage", 1)
        if args.next_stage:
            stage += 1
        if stage > state.get("settings", {}).get("max_stages", math.inf):
            raise error("The idea stage budget has been reached.")
        state["stage"] = stage
        state.setdefault("ideas", []).append({
            "idea": args.text, "category": args.category, "notes": args.notes, "stage": stage, "time": now(),
        })
    elif action == "note":
        if args.id and (state["active"] or {}).get("id") != args.id:
            get_entry(state, args.id, error)
        state.setdefault("notes", []).append({"kind": args.kind, "id": args.id, "text": args.text, "time": now()})
    elif action == "tokens":
        return record_usage(args, state, error)
    elif action == "restore":
        entry = get_entry(state, args.id, error)
        if not entry.get("commit"):
            raise error("This trial has no saved commit.")
        tree = run / entry["id"]
        if not tree.exists():
            git(run / "repo", "worktree", "add", "--detach", str(tree), entry["commit"])
        require_clean(tree, entry["commit"])
        print(str(tree))
        return False
    else:
        candidates = []
        for item in state["trials"]:
            tree = run / item["id"]
            if item.get("kept") or not item.get("commit") or not tree.is_dir() or tree.resolve() != tree:
                continue
            try:
                require_clean(tree, item["commit"])
            except error:
                continue
            candidates.append(item)
        if args.yes:
            for item in candidates:
                tree = run / item["id"]
                git(run / "repo", "update-ref", f"refs/autoopt/trials/{item['id']}", item["commit"])
                git(run / "repo", "worktree", "remove", str(tree))
        print(json.dumps({"applied": args.yes, "worktrees": [item["id"] for item in candidates]}, indent=2))
        return False
    return True

