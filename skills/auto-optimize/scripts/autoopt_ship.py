"""Review a recorded optimization and deliver it through local Git or files."""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


class DeliveryError(ValueError):
    """The requested delivery cannot be completed safely."""


def register(sub):
    ship = sub.add_parser("ship", help="Preview or deliver a confirmed winner")
    ship.add_argument("--mode", choices=("patch", "branch", "copy", "pr", "issue"), required=True)
    ship.add_argument("--output", help="Local path for a reviewed patch or GitHub draft")
    ship.add_argument("--branch", help="Local branch to create, or head branch for a PR draft")
    ship.add_argument("--base", help="Base branch for a PR draft")
    ship.add_argument("--repository", help="GitHub OWNER/REPO for a draft")
    ship.add_argument("--title", help="Title for a GitHub draft")
    ship.add_argument("--compact-disclosure", action="store_true", help="Use a one-line provenance footer in a PR or issue draft")
    archive = sub.add_parser("archive", help="Preview or write a finished run's ZIP")
    archive.add_argument("--output", help="Local path for the ZIP")
    archive.add_argument("--include-logs", action="store_true", help="Include raw benchmark and gate logs")
    for parser in (ship, archive):
        parser.add_argument("--apply", action="store_true", help="Perform the reviewed local operation")
        parser.add_argument("--review", help="SHA-256 printed by the preview")


def git_result(tree, *arguments, input_data=None, stdin=None, stdout=subprocess.PIPE):
    return subprocess.run(
        ["git", "-c", "core.longpaths=true", "-C", str(tree), *arguments],
        input=input_data,
        stdin=stdin,
        stdout=stdout,
        stderr=subprocess.PIPE,
        check=False,
    )


def git(tree, *arguments, **streams):
    result = git_result(tree, *arguments, **streams)
    if result.returncode:
        details = result.stderr.decode("utf-8", errors="replace").strip()
        raise DeliveryError(f"Git {arguments[0]} failed in {tree}. {details}")
    return result.stdout


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode("utf-8")


def complete_entries(state):
    if state.get("finished") is not True or state.get("active"):
        raise DeliveryError("Finish the run before reviewing its delivery.")
    baseline = state["baseline"]
    winner_id = state["winner"]
    if winner_id == baseline["id"]:
        return baseline, None
    winner = next((entry for entry in state["trials"] if entry["id"] == winner_id), None)
    if winner is None or winner.get("kept") is not True:
        raise DeliveryError("The recorded winner is missing from the retained trials.")
    return baseline, winner


def paired_confirmed(state):
    from autoopt_control import delivery_confirmed
    return delivery_confirmed(state)


def committed_patch(repo, baseline, winner):
    start = baseline["commit"]
    end = winner["commit"]
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) for commit in (start, end)):
        raise DeliveryError("Expected full recorded Git commit IDs.")
    git(repo, "merge-base", "--is-ancestor", start, end)
    return git(
        repo, "diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv",
        "--no-renames", "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/",
        start, end, "--",
    )


def output_path(args, default):
    path = Path(args.output or default).expanduser().absolute()
    if path.is_symlink():
        raise DeliveryError(f"Choose an output path without a symbolic link. {path}")
    path = path.parent.resolve() / path.name
    if not path.parent.is_dir():
        raise DeliveryError(f"The output directory does not exist. {path.parent}")
    return path


def existing_output(path, data):
    if not path.exists() and not path.is_symlink():
        return False
    if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
        raise DeliveryError(f"Choose another output path. {path} already contains different data.")
    return True


def staging_file(path, data, preserve_mode=False):
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".autoopt-")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        if preserve_mode:
            shutil.copymode(path, temporary)
    except BaseException:
        temporary.unlink()
        raise
    return temporary


def publish_file(path, data):
    if existing_output(path, data):
        return True
    temporary = staging_file(path, data)
    try:
        if os.name == "nt":
            temporary.rename(path)
        else:
            os.link(temporary, path)
    except FileExistsError:
        existing_output(path, data)
        return True
    finally:
        temporary.unlink(missing_ok=True)
    return False


def content_plan(path, data):
    return {"output": str(path), "bytes": len(data), "sha256": checksum(data)}


def source_repo(state):
    if state.get("standalone"):
        raise DeliveryError("Use copy or patch delivery for a standalone-file run.")
    source = Path(state["source"]).resolve(strict=True)
    root = Path(git(source, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    if root != source:
        raise DeliveryError(f"The recorded source is no longer a repository root. {source}")
    return source


def branch_ref(repo, branch):
    if not branch or branch.startswith("-"):
        raise DeliveryError("Provide a local branch name with --branch.")
    reference = f"refs/heads/{branch}"
    git(repo, "check-ref-format", reference)
    checked = git(repo, "check-ref-format", "--branch", branch).decode("utf-8").strip()
    if checked != branch:
        raise DeliveryError(f"Use a literal local branch name. {branch}")
    return reference


def branch_exists_at(source, reference, commit):
    result = git_result(source, "show-ref", "--verify", "--hash", reference)
    if result.returncode == 0:
        if result.stdout.decode("ascii").strip() == commit:
            return True
        raise DeliveryError(f"{reference} exists at a different commit.")
    if result.returncode not in (1, 128):
        raise DeliveryError(f"Git could not check {reference}.")
    worktrees = git(source, "worktree", "list", "--porcelain", "-z")
    if f"branch {reference}".encode("utf-8") in worktrees.split(b"\0"):
        raise DeliveryError(f"{reference} is checked out in a worktree.")
    return False


def publish_branch(source, repo, reference, baseline_commit, winner_commit):
    if branch_exists_at(source, reference, winner_commit):
        return True
    git(source, "cat-file", "-e", f"{baseline_commit}^{{commit}}")
    if git_result(source, "cat-file", "-e", f"{winner_commit}^{{commit}}").returncode:
        revisions = f"{winner_commit}\n^{baseline_commit}\n".encode("ascii")
        with tempfile.TemporaryFile(dir=repo.parent) as pack:
            git(repo, "pack-objects", "--stdout", "--revs", "--thin", input_data=revisions, stdout=pack)
            pack.seek(0)
            git(source, "index-pack", "--stdin", "--fix-thin", stdin=pack)
        git(source, "cat-file", "-e", f"{winner_commit}^{{commit}}")
    if branch_exists_at(source, reference, winner_commit):
        return True
    git(
        source, "update-ref", "--no-deref", "-m", "auto-optimize: deliver reviewed winner",
        reference, winner_commit, "0" * len(winner_commit),
    )
    return False


def tree_blobs(repo, commit):
    blobs = {}
    entries = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, object_type, object_id = metadata.decode("ascii").split()
        if object_type != "blob" or mode not in {"100644", "100755"}:
            raise DeliveryError("Standalone copy requires regular files in both snapshots.")
        blobs[name.decode("utf-8")] = (mode, object_id)
    return blobs


def original_bytes(path):
    if path.resolve(strict=True) != path or not path.is_file():
        raise DeliveryError(f"Expected an ordinary original file at {path}.")
    return path.read_bytes()


def standalone_copy(repo, state, baseline, winner):
    snapshot = state.get("standalone", {})
    paths = snapshot.get("files")
    if not paths:
        raise DeliveryError("Copy delivery requires a standalone-file run.")
    starting = tree_blobs(repo, baseline["commit"])
    ending = tree_blobs(repo, winner["commit"])
    if paths.keys() != starting.keys() or paths.keys() != ending.keys():
        raise DeliveryError("Standalone copy requires the same mapped files in both snapshots. Use patch for file additions or deletions.")
    if any(starting[name][0] != ending[name][0] for name in paths):
        raise DeliveryError("Standalone copy requires original file modes. Use patch for mode changes.")
    files = []
    destinations = set()
    for name, destination in sorted(paths.items()):
        path = Path(destination)
        if not path.is_absolute() or path in destinations:
            raise DeliveryError(f"Expected a unique absolute path for {name}.")
        destinations.add(path)
        old_object = starting[name][1]
        new_object = ending[name][1]
        old = git(repo, "cat-file", "blob", old_object)
        original_hash = snapshot.get("sha256", {}).get(name)
        if original_hash and checksum(old) != original_hash:
            raise DeliveryError(f"Git normalized the original bytes for {name}. Use patch delivery.")
        new = old if old_object == new_object else git(repo, "cat-file", "blob", new_object)
        files.append((name, path, old, new))
    return files


def copy_status(files):
    matches_old = True
    matches_new = True
    drifted = []
    for _, path, old, new in files:
        current = original_bytes(path)
        matches_old &= current == old
        matches_new &= current == new
        if current != old:
            drifted.append(str(path))
    if matches_new:
        return True
    if not matches_old:
        raise DeliveryError(f"Original files changed after capture. Restore them or start a new run. {', '.join(drifted)}")
    return False


def copy_plan(files):
    return [
        {
            "file": name,
            "destination": str(path),
            "changed": old != new,
            "baseline_bytes": len(old),
            "baseline_sha256": checksum(old),
            "winner_bytes": len(new),
            "winner_sha256": checksum(new),
        }
        for name, path, old, new in files
    ]


def remove_staged(path):
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        path.chmod(0o600)
        path.unlink()


def publish_copy(files):
    if copy_status(files):
        return True
    staged = []
    published = []
    try:
        for _, path, old, new in files:
            if old == new:
                continue
            backup = staging_file(path, old, preserve_mode=True)
            staged.append(backup)
            replacement = staging_file(path, new, preserve_mode=True)
            staged.append(replacement)
            published.append((path, old, new, backup, replacement))
        if copy_status(files):
            return True
        changed = []
        try:
            for path, old, new, backup, replacement in published:
                if original_bytes(path) != old:
                    raise DeliveryError(f"The original changed during delivery. {path}")
                replacement.replace(path)
                changed.append((path, new, backup))
            if not copy_status(files):
                raise DeliveryError("The destination set changed during delivery.")
        except (OSError, DeliveryError) as error:
            incomplete = []
            for path, new, backup in reversed(changed):
                try:
                    if original_bytes(path) != new:
                        raise DeliveryError("Another process changed this file.")
                    backup.replace(path)
                except (OSError, DeliveryError) as rollback_error:
                    staged.remove(backup)
                    incomplete.append(f"{path} (backup {backup}, {rollback_error})")
            if incomplete:
                raise DeliveryError(f"{error} Rollback needs attention for {', '.join(incomplete)}.") from error
            raise
    finally:
        for temporary in staged:
            remove_staged(temporary)
    return False


def draft(args, state, baseline, winner, patch):
    if args.repository and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository):
        raise DeliveryError("Use OWNER/REPO for the GitHub repository.")
    if args.mode == "pr" and (not args.branch or not args.base):
        raise DeliveryError("Provide the intended --branch and --base for the PR draft.")
    title = args.title or (
        "Retain the benchmark-confirmed optimization" if args.mode == "pr"
        else "Follow up on the optimization benchmark"
    )
    if "\n" in title or "\r" in title:
        raise DeliveryError("Use a single-line title for the GitHub draft.")
    if patch:
        lines = [
            f"Baseline commit: `{baseline['commit']}`",
            f"Candidate commit: `{winner['commit']}`",
            "",
            "The baseline and candidate passed the gate before the paired comparison.",
            "",
        ]
        paired = state["paired"]
        rows = paired["runs"]
        settings = state.get("settings", {})
        if settings.get("metric"):
            metric = " ".join(settings["metric"].split())
            direction = "lower is better" if settings.get("direction") == "min" else "higher is better"
            lines.extend([f"Primary metric: {metric} ({direction})", ""])
        lines.extend([
            "| Paired result | Value |",
            "| --- | ---: |",
            f"| Baseline median | {paired['baseline_median']} |",
            f"| Candidate median | {paired['winner_median']} |",
            f"| Median gain per pair | {paired['median_paired_gain']} |",
            f"| Pairs favoring candidate | {paired['pairs_favoring_winner']} / {len(rows)} |",
            "",
            f"Reviewed patch SHA-256: `{checksum(patch)}`",
        ])
    else:
        lines = [
            f"Baseline commit: `{baseline['commit']}`",
            "",
            "The run ended without a confirmed deliverable.",
        ]
        if winner:
            lines.append(f"Exploratory candidate commit: `{winner['commit']}`")
    from autoopt_control import evidence_scope
    scope = evidence_scope(state)
    if getattr(args, "compact_disclosure", False):
        lines.extend(["", scope[0]])
    else:
        lines.extend(["", "## Automated search and verification", "", *scope])
    body = "\n".join(lines) + "\n"
    metadata = {
        "repository": args.repository,
        "title": title,
        "body": body,
    }
    if args.mode == "pr":
        metadata.update({"base": args.base, "head": args.branch})
    markdown = (f"# {title}\n\n" + body).encode("utf-8")
    return metadata, markdown


def archive_payload(run, state, patch, patch_name, include_logs):
    entries = {"state.json": json_bytes(state)}
    if patch is not None:
        entries[patch_name] = patch
    final_paths = [run / "final" / name for name in ("final-report.md", "dashboard.html")]
    final_paths.append(run / "confirmation.json")
    evidence_paths = [path for path in final_paths if path.exists() or path.is_symlink()]
    if include_logs:
        evidence_paths.extend((run / "logs").rglob("*.log"))
    for path in evidence_paths:
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            raise DeliveryError(f"Expected a regular run artifact. {path}")
        entries[path.relative_to(run).as_posix()] = path.read_bytes()
    manifest = {
        name: {"bytes": len(data), "sha256": checksum(data)}
        for name, data in sorted(entries.items())
    }
    entries["manifest.json"] = json_bytes(manifest)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in sorted(entries.items()):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return output.getvalue(), sorted(entries)


def handle(args, run, state):
    if args.apply != bool(args.review):
        raise DeliveryError("Preview the operation first. Use --apply and --review together.")
    baseline, winner = complete_entries(state)
    mode = "archive" if args.action == "archive" else args.mode
    if args.action == "ship":
        if getattr(args, "compact_disclosure", False) and mode not in {"pr", "issue"}:
            raise DeliveryError("--compact-disclosure is available for PR and issue drafts.")
        if args.output and mode in {"branch", "copy"}:
            raise DeliveryError("--output is available for patch and GitHub draft delivery.")
        if args.branch and mode not in {"branch", "pr"}:
            raise DeliveryError("--branch is available for branch and PR delivery.")
        if args.base and mode != "pr":
            raise DeliveryError("--base is available for PR drafts.")
        if (args.repository or args.title) and mode not in {"pr", "issue"}:
            raise DeliveryError("--repository and --title are available for GitHub drafts.")
    confirmed = winner is not None and paired_confirmed(state)
    if mode not in {"issue", "archive"} and not confirmed:
        raise DeliveryError("Delivery requires a winner confirmed by the final paired comparison and all required correctness checks.")
    repo = run / "repo"
    include_candidate = mode == "archive" and winner is not None
    patch = committed_patch(repo, baseline, winner) if confirmed or include_candidate else None
    if confirmed and not patch:
        raise DeliveryError("The confirmed winner has an empty diff against the baseline.")
    plan = {
        "mode": mode,
        "baseline_commit": baseline["commit"],
        "candidate_commit": winner["commit"] if winner else None,
        "confirmed": confirmed,
    }
    if patch is not None:
        plan["patch_sha256"] = checksum(patch)
    if mode == "branch":
        source = source_repo(state)
        reference = branch_ref(source, args.branch)
        plan.update({"source": str(source), "branch": args.branch})
        git(source, "cat-file", "-e", f"{baseline['commit']}^{{commit}}")
        already_applied = branch_exists_at(source, reference, winner["commit"])
    elif mode == "copy":
        files = standalone_copy(repo, state, baseline, winner)
        plan["files"] = copy_plan(files)
        already_applied = copy_status(files)
    else:
        if mode == "archive":
            patch_name = "winner.patch" if confirmed else "candidate.patch"
            data, names = archive_payload(run, state, patch, patch_name, args.include_logs)
            path = output_path(args, run / "archive.zip")
            plan["entries"] = names
        elif mode in {"pr", "issue"}:
            metadata, data = draft(args, state, baseline, winner, patch)
            path = output_path(args, run / f"github-{mode}-draft.md")
            plan["draft"] = metadata
        else:
            data = patch
            path = output_path(args, run / "reviewed-winner.patch")
        plan.update(content_plan(path, data))
        already_applied = existing_output(path, data)
    review = checksum(json_bytes(plan))
    if args.apply:
        if args.review.lower() != review:
            raise DeliveryError("The delivery differs from the reviewed preview. Run the preview again.")
        if mode == "branch":
            already_applied = publish_branch(source, repo, reference, baseline["commit"], winner["commit"])
        elif mode == "copy":
            already_applied = publish_copy(files)
        else:
            already_applied = publish_file(path, data)
    result = {
        **plan,
        "review": review,
        "status": "already_applied" if already_applied else "applied" if args.apply else "preview",
    }
    if patch is not None and mode != "archive":
        result["diff"] = patch.decode("utf-8", errors="backslashreplace")
    return result
