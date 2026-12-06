"""Portable benchmark and worktree runner for the auto-optimize skill."""

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from autoopt_files import atomic_write as write_bytes, digest, load_digest_cache
import autoopt_control as control
import autoopt_equivalence as equivalence
import autoopt_report as reporting
import autoopt_resources as resources
import autoopt_ship as shipping
import autoopt_transfer as transfer


class RunError(Exception):
    """A configuration, worktree, command or benchmark error."""


class OutputDifference(RunError):
    """A successful emitter returned bytes differing from the frozen baseline."""


def is_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, data):
    write_bytes(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


@contextmanager
def run_lock(run):
    with (run / ".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RunError("Another operation holds this run lock.") from error
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def git(tree, *arguments):
    completed = subprocess.run(
        ["git", "-c", "core.longpaths=true", "-C", str(tree), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if completed.returncode:
        details = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RunError(f"Git {arguments[0]} failed: {details}")
    return completed.stdout


def git_text(tree, *arguments):
    return git(tree, *arguments).decode("utf-8").strip()


def require_clean(tree, commit=None):
    if git_text(tree, "status", "--porcelain"):
        raise RunError(f"Commit intended changes and clear generated files in {tree}.")
    if commit and git_text(tree, "rev-parse", "HEAD") != commit:
        raise RunError(f"The benchmark worktree moved away from {commit}.")


def read_config(path):
    spec = read_json(path)
    required = {"benchmark", "gate", "metric", "files", "seeds"}
    optional = {"direction", "min_gain_pct", "noise_multiplier", "timeout_seconds", "max_trials",
                "observe", "checks", "profile", "launcher", "max_hours", "max_stages", "max_reported_tokens", "gate_each_seed",
                "heldout", "heldout_gate", "heldout_checks", "monitor_gpu", "resources", "confirmation_alpha", "confirmation_seeds", "equivalence"}
    if not isinstance(spec, dict) or not required <= spec.keys() or spec.keys() - required - optional:
        raise RunError("Invalid config keys. Use the schema in SKILL.md.")
    for key in ("benchmark", "gate"):
        if not isinstance(spec[key], list) or not spec[key] or not all(
            isinstance(arg, str) and arg for arg in spec[key]
        ):
            raise RunError(f"{key} must be a nonempty array of command arguments.")
    files = spec["files"]
    if not isinstance(files, list) or not all(isinstance(item, str) and item for item in files):
        raise RunError("files must list the benchmark, gate and other frozen inputs.")
    if not isinstance(spec["metric"], str) or not spec["metric"].strip():
        raise RunError("metric must be a nonempty JSON field name.")
    seeds = spec["seeds"]
    if not isinstance(seeds, list) or len(seeds) < 3 or any(type(seed) is not int for seed in seeds):
        raise RunError("Provide at least three integer seeds.")
    if len(set(seeds)) != len(seeds):
        raise RunError("Use a different seed for every repetition.")
    spec.setdefault("direction", "min")
    if spec["direction"] not in ("min", "max"):
        raise RunError("direction must be min or max.")
    for key, default, lower in (
        ("min_gain_pct", 2, 0),
        ("noise_multiplier", 2, 0),
        ("timeout_seconds", 300, 1),
    ):
        value = spec.setdefault(key, default)
        if not is_number(value) or value < lower:
            raise RunError(f"{key} must be a finite number >= {lower}.")
    budget = spec.setdefault("max_trials", 4)
    if type(budget) is not int or budget < 1:
        raise RunError("max_trials must be a positive integer.")
    control.validate(spec, RunError)
    try:
        resources.configure(spec)
    except ValueError as exc:
        raise RunError(str(exc)) from exc
    return spec


def fingerprints(config, spec, cache=None):
    paths = [config, *((config.parent / name).resolve() for name in spec["files"])]
    return {str(path): digest(path, cache) for path in paths}


def contract_sha256(config, spec, frozen):
    # Keep the signed-off contents comparable after moving a bundle between hosts.
    claims = [frozen[str(config)], [[name, frozen[str((config.parent / name).resolve())]] for name in spec["files"]]]
    return hashlib.sha256(json.dumps(claims, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def command_for(arguments, config, tree, seed):
    expanded = []
    for arg in arguments:
        for key, value in (
            ("{python}", sys.executable),
            ("{spec}", str(config.parent)),
            ("{tree}", str(tree)),
            ("{seed}", str(seed)),
        ):
            arg = arg.replace(key, value)
        expanded.append(arg)
    if Path(expanded[0]).suffix.lower() in {".bat", ".cmd"}:
        raise RunError("Use an executable directly, or pwsh.exe -File with a trusted script.")
    return expanded


def invoke(stage, config, spec, tree, seed, log, arguments=None):
    log.parent.mkdir(parents=True, exist_ok=True)
    arguments = spec[stage] if arguments is None else arguments
    if stage == "benchmark":
        arguments = spec.get("launcher", []) + arguments
    argv = command_for(arguments, config, tree, seed)
    env = {
        **os.environ,
        "AUTOOPT_SEED": str(seed),
        "AUTOOPT_TREE": str(tree),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    costs = {}
    monitored = stage == "benchmark" and "resources" in spec
    try:
        if monitored:
            resources.advise_eviction(config.parent, spec["resources"].get("evict_files", []))
        with log.with_suffix(".stdout.log").open("wb") as out, log.with_suffix(".stderr.log").open("wb") as err:
            rc, measured = resources.measure(argv, spec["resources"] if monitored else {"collect": ["wall_seconds"], "sample_ms": 1000},
                                             cwd=tree, env=env, timeout=spec["timeout_seconds"], stdout=out, stderr=err)
        if rc:
            raise RunError(f"{stage} exited with {rc}. Logs: {log.parent}")
        if monitored:
            costs = measured
            write_json(log.with_suffix(".resources.json"), costs)
    except subprocess.TimeoutExpired as error:
        raise RunError(f"{stage} ran past its timeout. Logs: {log.parent}") from error
    except OSError as error:
        raise RunError(f"Could not launch {stage}: {error}") from error
    except (ImportError, ValueError, RuntimeError) as error:
        raise RunError(f"Resource measurement failed: {error}") from error
    if stage != "benchmark":
        return None
    names = [spec["metric"], *spec["observe"]]
    if set(names) <= costs.keys():
        return costs
    try:
        output = log.with_suffix(".stdout.log").read_bytes()
        metrics = {**json.loads(output.decode("utf-8").strip().splitlines()[-1]), **costs}
        if all(is_number(metrics[name]) for name in names):
            return {name: metrics[name] for name in names}
    except (UnicodeError, ValueError, IndexError, KeyError, TypeError):
        pass
    raise RunError(f"Expected finite numbers for {', '.join(names)} on the final JSON line. Logs: {log.parent}")


def check_revision(config, spec, tree, logs):
    seeds = spec["seeds"] if spec["gate_each_seed"] else spec["seeds"][:1]
    for index, seed in enumerate(seeds, 1):
        name = f"gate-{index}" if spec["gate_each_seed"] else "gate"
        invoke("gate", config, spec, tree, seed, logs / name)
    for name, arguments in spec["checks"].items():
        invoke("check", config, spec, tree, seeds[0], logs / f"check-{name}", arguments)


def exact_outputs(config, spec, tree, seeds, logs, expected=None, field="outputs"):
    hashes = {}
    for name, argv in spec.get("equivalence", {}).get(field, {}).items():
        hashes[name] = {}
        for seed in seeds:
            log = logs / "exact" / ("output-" + name) / str(seed)
            invoke("byte-exact output", config, spec, tree, seed, log, argv)
            data = log.with_suffix(".stdout.log")
            value = digest(data)
            data.unlink()
            hashes[name][str(seed)] = value
            if expected is not None and expected.get(name, {}).get(str(seed)) != value:
                raise OutputDifference(f"Byte-exact output {name} differs from the baseline at seed {seed}.")
    return hashes


def measure(config, spec, tree, commit, logs, expected_outputs=None):
    require_clean(tree, commit)
    check_revision(config, spec, tree, logs)
    outputs = exact_outputs(config, spec, tree, spec["seeds"], logs, expected_outputs)
    rows = [
        invoke("benchmark", config, spec, tree, seed, logs / f"sample-{index}")
        for index, seed in enumerate(spec["seeds"], 1)
    ]
    require_clean(tree, commit)
    result = {
        "values": [row[spec["metric"]] for row in rows],
        "observed": {name: [row[name] for row in rows] for name in spec["observe"]},
    }
    if outputs:
        result["exact_outputs"] = outputs
    if "resources" in spec:
        limits = spec["resources"]["limits"]
        result["violations"] = resources.violations({name: [row[name] for row in rows] for name in limits}, limits)
    return result


def capture_profile(config, spec, tree, commit, log):
    require_clean(tree, commit)
    try:
        invoke("profile", config, spec, tree, spec["seeds"][0], log)
    except RunError as error:
        return str(error)
    finally:
        require_clean(tree, commit)
    return "captured"


def performance(parent, values, spec):
    baseline = statistics.median(parent)
    candidate = statistics.median(values)
    mad = statistics.median(abs(value - baseline) for value in parent)
    gain = baseline - candidate if spec["direction"] == "min" else candidate - baseline
    noise = spec["noise_multiplier"] * 1.4826 * mad
    minimum = abs(baseline) * spec["min_gain_pct"] / 100
    return {
        "parent_median": baseline,
        "median": candidate,
        "gain": gain,
        "noise_band": noise,
        "minimum_gain": minimum,
        "kept": gain > noise and gain >= minimum,
    }


def pair(run, config, spec, baseline, winner, label="paired"):
    rows = []
    sides = {"baseline": baseline, "winner": winner}
    logs = run / "logs" / label
    schedule = control.confirmation_seeds(spec)
    expected = None
    for side, entry in sides.items():
        tree = run / entry["id"]
        require_clean(tree, entry["commit"])
        check_revision(config, {**spec, "seeds": schedule}, tree, logs / side)
        field = "outputs" if label == "paired" else "heldout_outputs"
        expected = exact_outputs(config, spec, tree, schedule, logs / side, expected, field)
        if expected:
            write_json(logs / side / "exact-outputs.json", expected)
    for index, seed in enumerate(schedule):
        row = {"seed": seed, "pass": 1}
        order = list(sides) if index % 2 == 0 else list(reversed(sides))
        for side in order:
            metrics = invoke("benchmark", config, spec, run / sides[side]["id"], seed,
                             logs / f"{index + 1}-{side}")
            row[side] = metrics[spec["metric"]]
            if spec["observe"]:
                row.setdefault("observed", {})[side] = {name: metrics[name] for name in spec["observe"]}
        rows.append(row)
    for entry in sides.values():
        require_clean(run / entry["id"], entry["commit"])
    return rows


def confirm_selection(run, config, spec, state, baseline, winner, cache):
    """Spend this run's fixed-schedule confirmation once, including interruptions."""
    ledger = run / "confirmation.json"
    design = {"baseline": baseline["commit"], "candidate": winner["commit"],
              "config_sha256": state["fingerprints"][str(config)],
              "min_gain_pct": spec["min_gain_pct"], "basis": spec["confirmation_basis"]}
    if "confirmation_test" in spec:
        design.update(confirmation_test=spec["confirmation_test"], alpha=spec["confirmation_alpha"],
                      seeds=control.confirmation_seeds(spec))
    if ledger.exists():
        previous = read_json(ledger)
        if previous["design"] == design and previous["status"] in {"complete", "different"}:
            state.update(previous["evidence"])
            state["confirmation"] = {"status": previous["status"], "design": design}
            return
        state["confirmation"] = {"status": "spent", "design": design}
        return
    if any(h.get("paired") for h in state.get("finish_history", [])):
        state["confirmation"] = {"status": "spent", "design": design}
        return
    reservation = {"status": "reserved", "design": design}
    write_json(ledger, reservation)
    evidence = {}
    for label in ("paired", "heldout"):
        if label == "heldout" and "heldout" not in spec:
            continue
        timing = spec if label == "paired" else {**spec, "benchmark": spec["heldout"], "gate": spec.get("heldout_gate", spec["gate"])}
        try:
            evidence[label] = control.assess(pair(run, config, timing, baseline, winner, label), spec)
        except OutputDifference as exc:
            evidence[label] = {"confirmed": False, "error": str(exc), "runs": []}
            reservation["status"] = "different"
            break
    cases = {}
    seed = control.confirmation_seeds(spec)[0]
    for name, argv in spec["heldout_checks"].items():
        cases[name] = {}
        for side, entry in (("baseline", baseline), ("winner", winner)):
            tree = run / entry["id"]
            try:
                invoke("heldout check", config, spec, tree, seed, run / "logs" / "heldout-checks" / ("case-" + name) / side, argv)
            except RunError:
                cases[name][side] = "failed"
            else:
                cases[name][side] = "pass"
            require_clean(tree, entry["commit"])
    evidence["heldout_checks"] = cases
    if fingerprints(config, spec, cache) != state["fingerprints"]:
        raise RunError("Frozen inputs changed during confirmation.")
    if reservation["status"] == "reserved":
        reservation["status"] = "complete"
    write_json(ledger, {**reservation, "evidence": evidence})
    state.update(evidence)
    state["confirmation"] = reservation


def init(args, run):
    config = Path(args.config).resolve()
    spec = read_config(config)
    spec["confirmation_test"] = "paired_minimum"
    spec["confirmation_seeds"] = control.confirmation_seeds(spec, random.SystemRandom())
    directories = [(config.parent / p).resolve() for p in spec["files"] if (config.parent / p).is_dir()]
    if any(run.is_relative_to(d) for d in directories):
        raise RunError("Place the run outside frozen input directories.")
    cache = {}
    frozen = fingerprints(config, spec, cache)
    store = run / "repo"
    standalone = None
    if args.source:
        source = Path(git_text(Path(args.source).resolve(), "rev-parse", "--show-toplevel")).resolve()
        if run.is_relative_to(source):
            raise RunError("Place the run directory outside the source repository.")
        if any(Path(path).is_relative_to(source) for path in frozen) or any(source.is_relative_to(d) for d in directories):
            raise RunError("Place the config and its frozen files outside the source repository.")
        dirty = bool(git_text(source, "status", "--porcelain"))
        object_format = git_text(source, "rev-parse", "--show-object-format")
        run.mkdir(parents=True)
        bundle = run / "source.bundle"
        git(source, "bundle", "create", str(bundle), "HEAD")
        git(run, "init", "--quiet", f"--object-format={object_format}", str(store))
        # The bundle includes .gitattributes but excludes repository-local checkout settings.
        for key, default in (("core.autocrlf", "false"), ("core.eol", "native")):
            value = git_text(source, "config", "--default", default, "--get", key)
            git(store, "config", key, value)
        baseline, bundled_ref = git_text(store, "bundle", "unbundle", str(bundle)).split()
        if bundled_ref != "HEAD":
            raise RunError("The source bundle did not contain the expected HEAD.")
        git(store, "update-ref", "refs/heads/autoopt-base", baseline)
        bundle.unlink()
    else:
        standalone, baseline = control.snapshot(args.file, run, frozen, git, git_text, digest, RunError)
        source, dirty = None, False
    git(store, "worktree", "add", "--detach", str(run / "A0"), baseline)
    state = {
        "source": str(source) if source else None,
        "source_had_uncommitted_changes": dirty,
        "config": str(config),
        "fingerprints": frozen,
        "contract_sha256": contract_sha256(config, spec, frozen),
        "baseline": {"id": "A0", "commit": baseline},
        "winner": "A0",
        "active": None,
        "trials": [],
        "finished": False,
        "created_at": control.now(),
        "settings": control.settings(spec),
    }
    write_json(run / "input-digests.json", cache)
    if standalone:
        state["standalone"] = standalone
    if spec.get("equivalence", {}).get("mode") == "tolerant":
        state["verification_id"] = uuid.uuid4().hex
        state["verification_schema"] = 2
    return state

def mutate(args, run, state, config, spec, cache=None):
    action = args.action
    winner_id = state["winner"]
    baseline = state["baseline"]
    winner = baseline if winner_id == "A0" else next(
        trial for trial in state["trials"] if trial["id"] == winner_id
    )
    if state["finished"]:
        raise RunError("This run is complete. Use status to read it.")
    if "equivalence" in spec and action in {"baseline", "score", "finish"}:
        host = equivalence.machine(state["contract_sha256"])
        if state.setdefault("benchmark_host", host) != host:
            raise RunError("Use the original benchmark machine for selection and timing confirmation.")
    if action == "baseline":
        if "values" in baseline:
            raise RunError("The baseline is already recorded.")
        state.setdefault("hardware", []).append(control.hardware("baseline", spec["monitor_gpu"]))
        baseline.update(measure(config, spec, run / "A0", baseline["commit"], run / "logs" / "A0"))
        if "profile" in spec:
            baseline["profile"] = capture_profile(config, spec, run / "A0", baseline["commit"],
                                                  run / "logs" / "A0" / "profile")
        return
    if "values" not in baseline:
        raise RunError("Measure the baseline first.")
    active = state["active"]
    if action == "start":
        if active:
            raise RunError(f"{active['id']} is already active.")
        control.check_budget(state, spec, RunError)
        parent = winner
        if args.from_iteration is not None:
            result = resources.pareto(reporting.iteration_rows(state), control.settings(spec))
            if args.from_iteration not in result.get("front", []):
                raise RunError("--from requires a feasible iteration on the measured resource Pareto front.")
            parent = control.get_entry(state, args.from_iteration, RunError)
        trial_id = f"A{len(state['trials']) + 1}"
        git(run / "repo", "worktree", "add", "--detach", str(run / trial_id), parent["commit"])
        state["active"] = {
            "id": trial_id, "idea": args.idea, "parent": parent["id"],
            "category": args.category, "stage": state.get("stage", 1),
        }
        return
    if action in {"score", "discard"}:
        if not active:
            raise RunError("No trial is active.")
        trial_id = active["id"]
        if action == "discard":
            active.update({"kept": False, "discard_reason": args.reason})
        else:
            tree = run / trial_id
            require_clean(tree)
            commit, *parents = git_text(tree, "rev-list", "--parents", "-n", "1", "HEAD").split()
            parent = control.get_entry(state, active["parent"], RunError)
            if parents != [parent["commit"]]:
                raise RunError("Commit the candidate as one child of its measured parent.")
            active["commit"] = commit
            if spec["monitor_gpu"]:
                state.setdefault("hardware", []).append(control.hardware(trial_id, True))
            git(run / "repo", "update-ref", f"refs/autoopt/trials/{trial_id}", commit)
            try:
                active.update(measure(config, spec, tree, commit, run / "logs" / trial_id, baseline.get("exact_outputs")))
            except RunError as error:
                active.update({"kept": False, "error": str(error)})
            else:
                active.update(performance(winner["values"], active["values"], spec))
                if parent["id"] != winner_id:
                    active["compared_to"] = winner_id
                    active["selection_median"] = active["parent_median"]
                    active["parent_median"] = statistics.median(parent["values"])
                if "resources" in spec:
                    active["kept"] = not active["violations"] and (active["kept"] or bool(winner.get("violations")))
                if active["kept"]:
                    state["winner"] = trial_id
        state["trials"].append(active)
        state["active"] = None
        return
    if active:
        raise RunError(f"Score or discard {active['id']} before finishing.")
    if winner.get("violations"):
        raise RunError("No selected iteration satisfies the resource limits.")
    if winner_id != "A0":
        state.setdefault("hardware", []).append(control.hardware("finish", spec["monitor_gpu"]))
        confirm_selection(run, config, spec, state, baseline, winner, cache)
        if "profile" in spec:
            winner["profile"] = capture_profile(config, spec, run / winner["id"], winner["commit"],
                                                run / "logs" / winner["id"] / "final-profile")
        patch = git(run / "repo", "diff", "--binary", baseline["commit"], winner["commit"], "--")
        name = "winner.patch" if control.delivery_confirmed(state) else "candidate.patch"
        write_bytes(run / name, patch)
    state["finished"] = True
    state["finished_at"] = control.now()


def verify_deployment(args, state):
    config = Path(args.config).resolve()
    spec = read_config(config)
    cache = {}
    frozen = fingerprints(config, spec, cache)
    contract = contract_sha256(config, spec, frozen)
    spec["confirmation_seeds"] = state.get("settings", {}).get("confirmation_seeds", control.confirmation_seeds(spec))
    if contract != state.get("contract_sha256"):
        raise RunError("Deployment verification requires the same frozen contract and a run with a portable contract digest.")
    baseline, winner = shipping.complete_entries(state)
    if not state.get("finished") or not winner:
        raise RunError("Deployment verification requires a finished selection.")
    target = getattr(args, "target", None)
    rule = spec.get("equivalence", {})
    host = None
    if rule.get("mode") == "tolerant":
        if target not in rule["targets"]:
            raise RunError("Select a frozen deployment target with --target.")
        host = equivalence.machine(contract)
        if host == state.get("benchmark_host"):
            raise RunError("Tolerance verification requires a different deployment machine.")
    elif target:
        raise RunError("--target is only used for a frozen tolerant equivalence contract.")
    environment = control.hardware("deployment", spec["monitor_gpu"])
    if rule.get("mode") == "tolerant" and not equivalence.matches_platform(rule, target, environment):
        raise RunError(f"Executing platform or architecture differs from the frozen target {target}.")
    sides = (("baseline", Path(args.baseline_tree).resolve(), baseline),
             ("candidate", Path(args.candidate_tree).resolve(), winner))
    out = Path(args.out).resolve()
    if any(out.is_relative_to(tree) for _, tree, _ in sides) or any(out.is_relative_to(Path(p)) for p in frozen):
        raise RunError("Place deployment receipts outside the checkouts and frozen inputs.")
    for _, tree, entry in sides:
        require_clean(tree, entry["commit"])
    out.mkdir(parents=True, exist_ok=False)
    schedule = control.confirmation_seeds(spec)
    receipt = {"verification_schema": 2, "status": "pass", "contract_sha256": contract, "environment": environment,
               "scope": "correctness on the executing deployment", "revisions": {}}
    commands = equivalence.check_commands(spec)
    receipt["check_seeds"] = equivalence.check_schedule(spec, schedule)
    if host:
        receipt.update(target=target, host_sha256=host, benchmark_host=state["benchmark_host"],
                       verification_id=state["verification_id"])
    expected_outputs = {}
    for side, tree, entry in sides:
        logs = out / side
        results, executed = {}, {}
        for name, argv in commands.items():
            results[name] = "pass"
            executed[name] = []
            for seed in receipt["check_seeds"][name]:
                log = logs / name / str(seed)
                status = "pass"
                try:
                    invoke("verification", config, spec, tree, seed, log, argv)
                except RunError:
                    status = results[name] = "failed"
                    receipt["status"] = "different"
                evidence = {"seed": seed, "status": status}
                for channel in ("stdout", "stderr"):
                    path = log.with_suffix(f".{channel}.log")
                    if path.is_file():
                        evidence[channel + "_sha256"] = digest(path)
                executed[name].append(evidence)
                if status == "failed":
                    break
        require_clean(tree, entry["commit"])
        receipt["revisions"][side] = {"commit": entry["commit"], "checks": results, "check_runs": executed}
        if rule.get("mode") == "exact":
            for field in ("outputs", "heldout_outputs"):
                if field in rule:
                    try:
                        hashes = exact_outputs(config, spec, tree, schedule, logs / field, expected_outputs.get(field), field)
                        receipt["revisions"][side]["exact_" + field] = hashes
                        expected_outputs[field] = hashes
                    except RunError as exc:
                        receipt["revisions"][side][field + "_error"] = str(exc)
                        receipt["status"] = "different"
            require_clean(tree, entry["commit"])
    if fingerprints(config, spec, cache) != frozen:
        raise RunError("Frozen inputs changed during deployment verification.")
    write_json(out / "verification.json", receipt)
    print(json.dumps(receipt, indent=2))
    return receipt["status"] == "pass"


def accept_verification(args, state):
    receipt = read_json(Path(args.receipt))
    target = receipt.get("target") if isinstance(receipt, dict) else None
    if not state.get("finished") or not equivalence.valid_receipt(state, target, receipt):
        raise RunError("Receipt does not verify this selection, deployment target and frozen checks.")
    if getattr(args, "logs", None) is not None:
        equivalence.verify_logs(receipt, args.logs, digest)
    state.setdefault("deployments", {})[target] = receipt


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", help="Path to the optimization run")
    sub = parser.add_subparsers(dest="action", required=True)
    setup = sub.add_parser("init")
    sources = setup.add_mutually_exclusive_group(required=True)
    sources.add_argument("--source")
    sources.add_argument("--file", action="append", help="Standalone file; repeat for each source file")
    setup.add_argument("--config", required=True)
    start = sub.add_parser("start")
    start.add_argument("--idea", required=True)
    start.add_argument("--category", default="")
    start.add_argument("--from", dest="from_iteration", help="branch from a feasible resource Pareto iteration")
    discard = sub.add_parser("discard")
    discard.add_argument("--reason", required=True)
    for action in ("baseline", "score", "status", "finish"):
        sub.add_parser(action)
    deployment = sub.add_parser("verify-deployment", help="replay frozen correctness checks against two clean deployment checkouts")
    for key in ("baseline-tree", "candidate-tree", "config", "out"):
        deployment.add_argument("--" + key, required=True)
    deployment.add_argument("--target", help="deployment name in a tolerant equivalence contract")
    export = sub.add_parser("export-verification", help="package the pinned revision snapshots for a deployment verifier")
    export.add_argument("--out", required=True, type=Path)
    export.add_argument("--include-inputs", action="store_true", help="also copy the frozen config and its listed inputs")
    replay = sub.add_parser("verify-package", help="replay a trusted verification package on its registered target")
    replay.add_argument("--package", required=True, type=Path)
    replay.add_argument("--target", required=True)
    replay.add_argument("--out", required=True, type=Path)
    replay.add_argument("--config", type=Path, help="locally supplied copy of the registered workload")
    receipt = sub.add_parser("accept-verification", help="attach a correctness receipt from a frozen deployment target")
    receipt.add_argument("--receipt", required=True)
    receipt.add_argument("--logs", type=Path, help="also verify the target's raw stdout and stderr files")
    control.register(sub)
    reporting.register(sub)
    shipping.register(sub)
    args = parser.parse_args()
    if not args.run and args.action not in {"doctor", "verify-package"}:
        parser.error("--run is required for this command")
    return args


def main():
    args = parse_arguments()
    if args.action == "doctor":
        control.doctor(args)
        return
    if args.action == "verify-package":
        if not transfer.replay(args.package, args.target, args.config, args.out, verify_deployment):
            sys.exit(1)
        return
    run = Path(args.run).resolve()
    state_file = run / "state.json"
    if args.action == "init":
        state = init(args, run)
        write_json(state_file, state)
    elif args.action == "verify-deployment":
        if not verify_deployment(args, read_json(state_file)):
            sys.exit(1)
        return
    elif args.action == "export-verification":
        with run_lock(run):
            result = transfer.export(run, read_json(state_file), args.out, args.include_inputs,
                                     read_config, fingerprints, contract_sha256)
        print(json.dumps(result, indent=2))
        return
    elif args.action == "status":
        state = read_json(state_file)
    elif args.action in {"table", "show", "path", "pareto", "dashboard", "report", "review-log"}:
        reporting.handle(args, run, read_json(state_file))
        return
    else:
        with run_lock(run):
            state = read_json(state_file)
            if args.action in {"ship", "archive"}:
                result = shipping.handle(args, run, state)
                print(json.dumps(result, indent=2, ensure_ascii=True))
                return
            if args.action in {"restore", "prune", "idea", "note", "tokens"}:
                if not control.record(args, run, state, git, git_text, require_clean, RunError):
                    return
            else:
                config = Path(state["config"])
                spec = read_config(config)
                cache_file = run / "input-digests.json"
                cache = {} if args.action == "finish" else load_digest_cache(cache_file)
                if fingerprints(config, spec, cache) != state["fingerprints"]:
                    raise RunError("The config or frozen inputs changed. Restore them or start a new run.")
                if "confirmation_seeds" in state.get("settings", {}):
                    spec["confirmation_seeds"] = state["settings"]["confirmation_seeds"]
                if "confirmation_test" in state.get("settings", {}):
                    spec["confirmation_test"] = state["settings"]["confirmation_test"]
                spec.update(state.get("overrides", {}))
                spec["confirmation_basis"] = "feasibility" if state["baseline"].get("violations") else "objective"
                state["settings"] = control.settings(spec)
                state.setdefault("created_at", control.now())
                if args.action == "accept-verification":
                    accept_verification(args, state)
                elif args.action in {"config", "reopen"}:
                    if not control.manage(args, run, state, spec, RunError):
                        return
                else:
                    mutate(args, run, state, config, spec, cache)
                state["settings"] = control.settings(spec)
                if fingerprints(config, spec, cache) != state["fingerprints"]:
                    raise RunError("The benchmark changed frozen inputs. The result was not saved.")
                write_json(cache_file, cache)
            write_json(state_file, state)
            if args.action == "accept-verification" and control.delivery_confirmed(state):
                baseline, winner = shipping.complete_entries(state)
                write_bytes(run / "winner.patch", shipping.committed_patch(run / "repo", baseline, winner))
                (run / "candidate.patch").unlink(missing_ok=True)
            if args.action in {"finish", "accept-verification"}:
                reporting.write_final(run, state)
    print(json.dumps(state, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (RunError, OSError, ValueError) as error:
        sys.exit(str(error))
