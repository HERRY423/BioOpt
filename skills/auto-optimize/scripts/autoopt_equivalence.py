"""Frozen output contracts and correctness receipts for deployment verification."""

import hashlib
import platform
import re
from pathlib import Path


def simple(name):
    return isinstance(name, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]+", name))


def validate(spec, arguments, error):
    rule = spec["equivalence"]
    if not isinstance(rule, dict):
        raise error("equivalence must specify an exact or tolerant mode")
    if rule.get("mode") == "exact":
        fields = {"outputs", "heldout_outputs"} if "heldout" in spec else {"outputs"}
        if set(rule) != fields | {"mode"}:
            raise error(f"exact equivalence requires byte emitters for {sorted(fields)}")
        for field in fields:
            outputs = rule[field]
            if (not isinstance(outputs, dict) or not outputs or not all(simple(k) and arguments(v) for k, v in outputs.items())
                    or len({k.casefold() for k in outputs}) != len(outputs)):
                raise error(f"exact {field} requires named commands emitting raw output bytes")
        return
    if rule.get("mode") == "tolerant" and set(rule) in ({"mode", "targets"}, {"mode", "targets", "target_platforms"}):
        targets = rule["targets"]
        if (not isinstance(targets, list) or not targets or not all(simple(t) for t in targets)
                or len({t.casefold() for t in targets}) != len(targets)):
            raise error("tolerant equivalence requires distinct deployment target names")
        if "target_platforms" in rule:
            platforms = rule["target_platforms"]
            if not isinstance(platforms, dict) or set(platforms) != set(targets):
                raise error("target_platforms must specify every frozen target")
            for target, profile in platforms.items():
                if (not isinstance(profile, dict) or set(profile) != {"platform", "architecture"}
                        or profile["platform"] not in ("linux", "win32", "darwin") or not simple(profile["architecture"])):
                    raise error(f"{target} requires a platform (linux, win32, darwin) and a CPU architecture")
        return
    raise error("equivalence requires exact with outputs or tolerant with targets")


def matches_platform(rule, target, environment):
    if "target_platforms" not in rule:
        return True
    expected = rule["target_platforms"].get(target)
    if not expected or not isinstance(environment, dict) or environment.get("platform") != expected["platform"]:
        return False
    def architecture(raw):
        name = str(raw or "").lower()
        return {"amd64": "x86_64", "aarch64": "arm64"}.get(name, name)
    return architecture(environment.get("architecture")) == architecture(expected["architecture"])


def machine(contract):
    # Only the digest leaves this process. Clones with the same ID fail closed.
    system = platform.system()
    identity = None
    if system == "Linux":
        path = Path("/etc/machine-id")
        if path.is_file():
            identity = path.read_text().strip()
            if identity == "uninitialized" or identity == "0" * 32:
                identity = None
    if system == "Windows":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            identity = winreg.QueryValueEx(key, "MachineGuid")[0]
    if system == "Darwin":
        import subprocess
        result = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                capture_output=True, text=True, check=True, timeout=10)
        match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', result.stdout)
        identity = match.group(1) if match else None
    if not identity:
        raise ValueError("an OS machine identifier is required for explicit equivalence modes")
    return hashlib.sha256(f"{contract}|{system}|{identity}".encode()).hexdigest()


def check_commands(spec):
    commands = {"gate": spec["gate"], **{"check-" + k: v for k, v in spec["checks"].items()},
                **{"case-" + k: v for k, v in spec["heldout_checks"].items()}}
    if "heldout" in spec:
        commands["heldout-gate-command"] = spec.get("heldout_gate", spec["gate"])
    return commands


def check_schedule(spec, seeds):
    return {name: seeds if spec["gate_each_seed"] and name in {"gate", "heldout-gate-command"} else seeds[:1]
            for name in check_commands(spec)}


def complete_runs(revision, schedule):
    runs = revision.get("check_runs")
    if not isinstance(runs, dict) or runs.keys() != schedule.keys():
        return False
    for name, seeds in schedule.items():
        rows = runs[name]
        if not isinstance(rows, list) or len(rows) != len(seeds):
            return False
        for row, seed in zip(rows, seeds):
            if (not isinstance(row, dict) or type(row.get("seed")) is not int or row["seed"] != seed
                    or row.get("status") != "pass" or any(not isinstance(row.get(k), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", row[k]) for k in ("stdout_sha256", "stderr_sha256"))):
                return False
    return True


def verify_logs(receipt, folder, digest):
    if receipt.get("verification_schema") != 2:
        raise ValueError("raw-log verification requires a receipt with per-seed hashes")
    for side, revision in receipt["revisions"].items():
        for name, rows in revision["check_runs"].items():
            for row in rows:
                for channel in ("stdout", "stderr"):
                    path = folder / side / name / f"{row['seed']}.{channel}.log"
                    if not path.is_file() or digest(path) != row[channel + "_sha256"]:
                        raise ValueError(f"missing or changed verification log: {path}")


def valid_receipt(state, target, receipt):
    settings = state.get("settings", {})
    rule = settings.get("equivalence", {})
    host = receipt.get("host_sha256") if isinstance(receipt, dict) else None
    search_host = state.get("benchmark_host")
    if (rule.get("mode") != "tolerant" or target not in rule["targets"] or not search_host
            or not isinstance(host, str) or not re.fullmatch("[a-f0-9]{64}", host) or host == search_host
            or receipt.get("target") != target or receipt.get("status") != "pass"
            or receipt.get("contract_sha256") != state.get("contract_sha256")
            or not state.get("verification_id") or receipt.get("verification_id") != state["verification_id"]
            or receipt.get("benchmark_host") != search_host
            or not settings.get("verification_schedule")
            or receipt.get("check_seeds") != settings["verification_schedule"]
            or not matches_platform(rule, target, receipt.get("environment"))):
        return False
    if any(type(seed) is not int for seeds in receipt["check_seeds"].values() for seed in seeds):
        return False
    schema = receipt.get("verification_schema", 1)
    if type(schema) is not int or schema not in (1, 2) or schema < state.get("verification_schema", 1):
        return False
    winner = next((r for r in state["trials"] if r["id"] == state["winner"]), {})
    revisions = receipt.get("revisions")
    checks = {k: "pass" for k in settings["verification_schedule"]}
    if not isinstance(revisions, dict) or set(revisions) != {"baseline", "candidate"}:
        return False
    return all(isinstance(revisions[side], dict) and entry.get("commit")
               and revisions[side].get("commit") == entry["commit"] and revisions[side].get("checks") == checks
               and (schema == 1 or complete_runs(revisions[side], settings["verification_schedule"]))
               for side, entry in (("baseline", state["baseline"]), ("candidate", winner)))


def pending(state):
    rule = state.get("settings", {}).get("equivalence", {})
    return [t for t in rule.get("targets", []) if not valid_receipt(state, t, state.get("deployments", {}).get(t))]
