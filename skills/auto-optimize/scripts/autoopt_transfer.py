"""Carry two pinned Git trees and a frozen workload to a deployment verifier."""

import json
import re
import shutil
from argparse import Namespace
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

from autoopt_files import digest
from autoopt_ship import complete_entries, git


CHECKOUT = {"core.autocrlf": ("false", "true", "input"), "core.eol": ("native", "lf", "crlf")}


def export(run, state, out, include_inputs, read_config, fingerprints, contract_sha256):
    base, winner = complete_entries(state)
    if winner is None or state.get("settings", {}).get("equivalence", {}).get("mode") != "tolerant":
        raise ValueError("a transfer requires a finished selection with a tolerant deployment contract")
    config = Path(state["config"])
    spec = read_config(config)
    frozen = fingerprints(config, spec)
    if frozen != state["fingerprints"] or contract_sha256(config, spec, frozen) != state.get("contract_sha256"):
        raise ValueError("the source contract no longer matches the finished selection")
    out = out.resolve()
    if out.exists() or out.is_relative_to(run) or any(out.is_relative_to(Path(p)) for p in frozen):
        raise ValueError("choose a new transfer directory outside the run and frozen inputs")
    out.parent.mkdir(parents=True, exist_ok=True)
    repo = run / "repo"
    with TemporaryDirectory(dir=out.parent) as temp:
        stage = Path(temp) / "package"
        stage.mkdir()
        commits = {name: entry["commit"] for name, entry in (("baseline", base), ("candidate", winner))}
        # Pack the tip commits and their complete trees. Unrelated history and parent trees stay local.
        objects = set()
        for commit in commits.values():
            objects.add(commit.encode("ascii"))
            objects.add(git(repo, "rev-parse", commit + "^{tree}").strip())
            for entry in git(repo, "ls-tree", "-r", "-t", "-z", commit).split(b"\0"):
                if entry:
                    _, kind, oid = entry.split(b"\t", 1)[0].split()
                    if kind in (b"blob", b"tree"):
                        objects.add(oid)
        pack = stage / "revisions.pack"
        with pack.open("wb") as stream:
            git(repo, "pack-objects", "--stdout", input_data=b"\n".join(sorted(objects)) + b"\n", stdout=stream)
        request = {"format": 1, "revisions": commits, "object_format": git(repo, "rev-parse", "--show-object-format").decode().strip(),
                   "pack_sha256": digest(pack), "contract_sha256": state["contract_sha256"],
                   "benchmark_host": state["benchmark_host"], "verification_id": state["verification_id"],
                   "confirmation_seeds": state["settings"]["confirmation_seeds"], "workload": None}
        request["checkout"] = {key: git(repo, "config", "--default", values[0], "--get", key).decode().strip().lower()
                               for key, values in CHECKOUT.items()}
        if include_inputs:
            folder = stage / "workload"
            folder.mkdir()
            shutil.copy2(config, folder / config.name)
            for name in spec["files"]:
                path = Path(name)
                if path.is_absolute() or PureWindowsPath(name).drive or ".." in path.parts or "\\" in name:
                    raise ValueError("bundled inputs need portable relative paths; external inputs can use --config on the target")
                src, dst = config.parent / path, folder / path
                if src.is_dir():
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
            copy = folder / config.name
            if contract_sha256(copy, spec, fingerprints(copy, spec)) != request["contract_sha256"]:
                raise ValueError("the copied workload differs from its frozen contract")
            request["workload"] = config.name
        (stage / "request.json").write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
        stage.rename(out)
    return {"package": str(out), "contract_sha256": request["contract_sha256"], "revisions": commits,
            "included_inputs": include_inputs}


def replay(package, target, config, out, verify):
    package, out = package.resolve(), out.resolve()
    request = json.loads((package / "request.json").read_bytes())
    if not isinstance(request, dict) or type(request.get("format")) is not int or request["format"] != 1:
        raise ValueError("unsupported deployment request format")
    algorithm = request.get("object_format")
    pattern = {"sha1": "[0-9a-f]{40}", "sha256": "[0-9a-f]{64}"}.get(algorithm) if isinstance(algorithm, str) else None
    commits = request.get("revisions")
    if (not pattern or not isinstance(commits, dict) or set(commits) != {"baseline", "candidate"}
            or any(not isinstance(v, str) or not re.fullmatch(pattern, v) for v in commits.values())):
        raise ValueError("invalid deployment revision IDs or object format")
    checkout = request.get("checkout")
    if (not isinstance(checkout, dict) or set(checkout) != set(CHECKOUT)
            or any(checkout[key] not in values for key, values in CHECKOUT.items())):
        raise ValueError("invalid frozen Git checkout policy")
    seeds = request.get("confirmation_seeds")
    if (not isinstance(seeds, list) or not seeds or any(type(s) is not int for s in seeds)
            or len(seeds) != len(set(seeds))):
        raise ValueError("invalid deployment seed schedule")
    for key, width in (("contract_sha256", 64), ("benchmark_host", 64), ("verification_id", 32)):
        if not isinstance(request.get(key), str) or not re.fullmatch(f"[0-9a-f]{{{width}}}", request[key]):
            raise ValueError(f"invalid deployment binding {key}")
    if config is None:
        filename = request.get("workload")
        if (not isinstance(filename, str) or not filename or filename in (".", "..") or
                Path(filename).name != filename or PureWindowsPath(filename).name != filename):
            raise ValueError("provide --config pointing to the registered workload on this machine")
        config = package / "workload" / filename
    if out.is_relative_to(package) or out.exists():
        raise ValueError("choose a new output directory outside the transfer")
    pack = package / "revisions.pack"
    if digest(pack) != request.get("pack_sha256"):
        raise ValueError("revision pack SHA-256 mismatch")
    state = {"finished": True, "winner": "candidate", "baseline": {"id": "baseline", "commit": commits["baseline"]},
             "trials": [{"id": "candidate", "commit": commits["candidate"], "kept": True}],
             "settings": {"confirmation_seeds": seeds},
             **{k: request[k] for k in ("benchmark_host", "contract_sha256", "verification_id")}}
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as temp:
        root = Path(temp)
        repo = root / "repo"
        git(root, "init", "--quiet", "--bare", "--object-format=" + algorithm, str(repo))
        with pack.open("rb") as stream:
            git(repo, "index-pack", "--stdin", stdin=stream)
        (repo / "shallow").write_bytes(("\n".join(sorted(set(commits.values()))) + "\n").encode())
        for key, value in checkout.items():
            git(repo, "config", key, value)
        for side, commit in commits.items():
            git(repo, "worktree", "add", "--quiet", "--detach", str(root / side), commit)
        args = Namespace(config=config, baseline_tree=root/"baseline", candidate_tree=root/"candidate",
                         out=root/"receipt", target=target)
        passed = verify(args, state)
        (root / "receipt").rename(out)
    return passed
