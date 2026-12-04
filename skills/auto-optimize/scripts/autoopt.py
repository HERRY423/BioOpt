"""Portable benchmark and worktree runner for the auto-optimize skill."""

import argparse
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import autoopt_control as control
import autoopt_report as reporting
import autoopt_ship as shipping


class RunError(Exception):
    """A configuration, worktree, command or benchmark error."""


def is_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_bytes(path, data):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def write_json(path, data):
    write_bytes(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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
                "observe", "checks", "profile", "launcher", "max_hours", "max_stages", "gate_each_seed",
                "heldout", "heldout_gate", "monitor_gpu"}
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
    return spec


def fingerprints(config, spec):
    paths = [config, *((config.parent / name).resolve() for name in spec["files"])]
    return {str(path): digest(path) for path in paths}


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
    try:
        result = subprocess.run(
            argv,
            cwd=tree,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=spec["timeout_seconds"],
        )
    except subprocess.TimeoutExpired as error:
        log.with_suffix(".stdout.log").write_bytes(error.stdout or b"")
        log.with_suffix(".stderr.log").write_bytes(error.stderr or b"")
        raise RunError(f"{stage} ran past its timeout. Logs: {log.parent}") from error
    except OSError as error:
        raise RunError(f"Could not launch {stage}: {error}") from error
    log.with_suffix(".stdout.log").write_bytes(result.stdout)
    log.with_suffix(".stderr.log").write_bytes(result.stderr)
    if result.returncode:
        raise RunError(f"{stage} exited with {result.returncode}. Logs: {log.parent}")
    if stage != "benchmark":
        return None
    names = [spec["metric"], *spec["observe"]]
    try:
        metrics = json.loads(result.stdout.decode("utf-8").strip().splitlines()[-1])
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


def measure(config, spec, tree, commit, logs):
    require_clean(tree, commit)
    check_revision(config, spec, tree, logs)
    rows = [
        invoke("benchmark", config, spec, tree, seed, logs / f"sample-{index}")
        for index, seed in enumerate(spec["seeds"], 1)
    ]
    require_clean(tree, commit)
    return {
        "values": [row[spec["metric"]] for row in rows],
        "observed": {name: [row[name] for row in rows] for name in spec["observe"]},
    }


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
    for label, entry in sides.items():
        tree = run / entry["id"]
        require_clean(tree, entry["commit"])
        check_revision(config, spec, tree, logs / label)
    for order in range(2):
        for index, seed in enumerate(spec["seeds"]):
            row = {"seed": seed, "pass": order + 1}
            labels = list(sides) if (order + index) % 2 == 0 else list(reversed(sides))
            for label in labels:
                metrics = invoke(
                    "benchmark", config, spec, run / sides[label]["id"], seed,
                    logs / f"{order + 1}-{index + 1}-{label}",
                )
                row[label] = metrics[spec["metric"]]
                if spec["observe"]:
                    row.setdefault("observed", {})[label] = {name: metrics[name] for name in spec["observe"]}
            rows.append(row)
    for entry in sides.values():
        require_clean(run / entry["id"], entry["commit"])
    return rows


def init(args, run):
    config = Path(args.config).resolve()
    spec = read_config(config)
    frozen = fingerprints(config, spec)
    store = run / "repo"
    standalone = None
    if args.source:
        source = Path(git_text(Path(args.source).resolve(), "rev-parse", "--show-toplevel")).resolve()
        if run.is_relative_to(source):
            raise RunError("Place the run directory outside the source repository.")
        if any(Path(path).is_relative_to(source) for path in frozen):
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
        "baseline": {"id": "A0", "commit": baseline},
        "winner": "A0",
        "active": None,
        "trials": [],
        "finished": False,
        "created_at": control.now(),
        "settings": control.settings(spec),
    }
    if standalone:
        state["standalone"] = standalone
    return state

def mutate(args, run, state, config, spec):
    action = args.action
    winner_id = state["winner"]
    baseline = state["baseline"]
    winner = baseline if winner_id == "A0" else next(
        trial for trial in state["trials"] if trial["id"] == winner_id
    )
    if state["finished"]:
        raise RunError("This run is complete. Use status to read it.")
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
        trial_id = f"A{len(state['trials']) + 1}"
        git(run / "repo", "worktree", "add", "--detach", str(run / trial_id), winner["commit"])
        state["active"] = {
            "id": trial_id, "idea": args.idea, "parent": winner_id,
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
            if parents != [winner["commit"]]:
                raise RunError("Commit the candidate as one child of the measured winner.")
            active["commit"] = commit
            if spec["monitor_gpu"]:
                state.setdefault("hardware", []).append(control.hardware(trial_id, True))
            git(run / "repo", "update-ref", f"refs/autoopt/trials/{trial_id}", commit)
            try:
                active.update(measure(config, spec, tree, commit, run / "logs" / trial_id))
            except RunError as error:
                active.update({"kept": False, "error": str(error)})
            else:
                active.update(performance(winner["values"], active["values"], spec))
                if active["kept"]:
                    state["winner"] = trial_id
        state["trials"].append(active)
        state["active"] = None
        return
    if active:
        raise RunError(f"Score or discard {active['id']} before finishing.")
    if winner_id != "A0":
        state.setdefault("hardware", []).append(control.hardware("finish", spec["monitor_gpu"]))
        rows = pair(run, config, spec, baseline, winner)
        state["paired"] = control.assess(rows, spec)
        if "heldout" in spec:
            heldout_spec = {**spec, "benchmark": spec["heldout"], "gate": spec.get("heldout_gate", spec["gate"])}
            holdout_rows = pair(run, config, heldout_spec, baseline, winner, "heldout")
            state["heldout"] = control.assess(holdout_rows, spec)
        if "profile" in spec:
            winner["profile"] = capture_profile(config, spec, run / winner["id"], winner["commit"],
                                                run / "logs" / winner["id"] / "final-profile")
        patch = git(run / "repo", "diff", "--binary", baseline["commit"], winner["commit"], "--")
        name = "winner.patch" if state["paired"]["confirmed"] else "candidate.patch"
        write_bytes(run / name, patch)
    state["finished"] = True
    state["finished_at"] = control.now()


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
    discard = sub.add_parser("discard")
    discard.add_argument("--reason", required=True)
    for action in ("baseline", "score", "status", "finish"):
        sub.add_parser(action)
    control.register(sub)
    reporting.register(sub)
    shipping.register(sub)
    args = parser.parse_args()
    if not args.run and args.action != "doctor":
        parser.error("--run is required for this command")
    return args


def main():
    args = parse_arguments()
    if args.action == "doctor":
        control.doctor(args)
        return
    run = Path(args.run).resolve()
    state_file = run / "state.json"
    if args.action == "init":
        state = init(args, run)
        write_json(state_file, state)
    elif args.action == "status":
        state = read_json(state_file)
    elif args.action in {"table", "show", "path", "dashboard", "report"}:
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
                if fingerprints(config, spec) != state["fingerprints"]:
                    raise RunError("The config or frozen inputs changed. Restore them or start a new run.")
                spec.update(state.get("overrides", {}))
                state.setdefault("created_at", control.now())
                if args.action in {"config", "reopen"}:
                    if not control.manage(args, run, state, spec, RunError):
                        return
                else:
                    mutate(args, run, state, config, spec)
                state["settings"] = control.settings(spec)
                if fingerprints(config, spec) != state["fingerprints"]:
                    raise RunError("The benchmark changed frozen inputs. The result was not saved.")
            write_json(state_file, state)
            if args.action == "finish":
                reporting.write_final(run, state)
    print(json.dumps(state, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (RunError, OSError, ValueError) as error:
        sys.exit(str(error))
