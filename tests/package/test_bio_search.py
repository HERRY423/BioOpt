"""Exercise the shipped example through the installed skills and their normal CLI."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from auto_optimize import cli
from conftest import ROOT


def run(*argv, env=None, check=True):
    return subprocess.run([str(x) for x in argv], capture_output=True, encoding="utf-8",
                          errors="replace", env=env, check=check)


@pytest.mark.parametrize("client", cli.CLIENTS)
def test_companion_skill_installs_and_runs_without_package_or_extras(tmp_path, client):
    skills = tmp_path / "client skills"
    assert cli.main(["install", "--client", client, "-d", str(skills), "bio-gates"]) == 0
    script = skills / "bio-gates/scripts/bio_gate.py"
    # -E -s -S removes environment injection and site packages while allowing
    # the standalone script to load its own sibling modules.
    result = run(sys.executable, "-E", "-s", "-S", script, "prove", "table")
    assert json.loads(result.stdout)["status"] == "pass"
    out = tmp_path / "fixtures"
    run(sys.executable, "-E", "-s", "-S", script, "fixture", "fetch", "de-search", "--dir", out)
    assert (out / "de-search.tsv").is_file()
    missing = run(sys.executable, "-E", "-s", "-S", script, "prove", "anndata", check=False)
    assert missing.returncode == 2 and "requires anndata" in json.loads(missing.stdout)["detail"]


@pytest.mark.parametrize("lossy", [False, True], ids=["lossless-wins", "holdout-rejects"])
def test_table_example_search(tmp_path, lossy):
    example = Path(ROOT) / "examples/bio-gates"
    skills, spec, search = (tmp_path / name for name in ("skill copies", "frozen spec", "run"))
    spec.mkdir()
    assert cli.main(["install", "--client", "codex", "-d", str(skills), "auto-optimize", "bio-gates"]) == 0
    bio_scripts = skills / "bio-gates/scripts"
    runner = skills / "auto-optimize/scripts/autoopt.py"
    env = {**os.environ, "PYTHONPATH": str(bio_scripts), "PYTHONDONTWRITEBYTECODE": "1"}
    for identifier in ("de-search", "de-holdout"):
        run(sys.executable, bio_scripts / "bio_gate.py", "fixture", "fetch", identifier, "--dir", spec)
    for filename in ("config.json", "driver.py"):
        shutil.copyfile(example / filename, spec / filename)

    def action(*args):
        return json.loads(run(sys.executable, runner, "--run", search, *args, env=env).stdout)

    def commit(tree):
        run("git", "-C", tree, "add", "table_writer.py")
        run("git", "-C", tree, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgSign=false", "commit", "-qm", "Change table serialization")

    source = example / "table_writer.py"
    original = source.read_text(encoding="utf-8")
    action("init", "--file", source, "--config", spec / "config.json")
    action("baseline")
    (search / "input-digests.json").write_bytes(b"incomplete cache")
    action("start", "--idea", "Drop a result row")
    tree = search / "A1"
    (tree / source.name).write_text(original.replace('writer.writerows(csv.reader(src, delimiter="\\t"))',
                                                     'writer.writerows(list(csv.reader(src, delimiter="\\t"))[:-1])'),
                                    encoding="utf-8")
    commit(tree)
    bad = action("score")["trials"][-1]
    assert not bad["kept"] and "gate exited with 1" in bad["error"]
    assert not list((search / "logs/A1").glob("sample*"))
    action("start", "--idea", "Avoid unnecessary quotes")
    tree = search / "A2"
    candidate = original.replace("csv.QUOTE_ALL", "csv.QUOTE_MINIMAL")
    if lossy:
        candidate = candidate.replace('writer.writerows(csv.reader(src, delimiter="\\t"))',
                                      'rows = csv.reader(src, delimiter="\\t")\n'
                                      '        writer.writerow(next(rows))\n'
                                      '        for gene, fc, padj, group in rows:\n'
                                      '            writer.writerow([gene, format(float(fc), "g"), padj, group])')
    (tree / source.name).write_text(candidate, encoding="utf-8")
    commit(tree)
    assert action("score")["trials"][-1]["kept"]
    assert not (search / "logs/heldout").exists()
    if lossy:
        attempt = run(sys.executable, runner, "--run", search, "finish", env=env, check=False)
        assert attempt.returncode != 0 and "gate exited with 1" in attempt.stderr
        assert not action("status")["finished"] and not (search / "winner.patch").exists()
        observed = json.loads((search / "logs/heldout/winner/gate.stdout.log").read_text())
        assert observed["status"] == "different" and "H013" in observed["detail"]
        assert run(sys.executable, runner, "--run", search, "ship", "--mode", "patch", env=env, check=False).returncode != 0
    else:
        final = action("finish")
        assert final["winner"] == "A2" and final["paired"]["confirmed"] and final["heldout"]["confirmed"]
        assert (search / "winner.patch").is_file()
        for side in ("baseline", "winner"):
            assert json.loads((search / f"logs/heldout/{side}/gate.stdout.log").read_text())["rows"] == 5
        run(sys.executable, runner, "--run", search, "report", "--lang", "zh", env=env)
        assert "留出数据" in (search / "final/final-report.zh.md").read_text(encoding="utf-8")
        output = tmp_path / "delivered.patch"
        args = ["ship", "--mode", "patch", "--output", output]
        preview = action(*args)
        refused = run(sys.executable, runner, "--run", search, *args, "--apply", "--review", "0"*64, env=env, check=False)
        assert refused.returncode != 0 and not output.exists()
        assert action(*args, "--apply", "--review", preview["review"])["status"] == "applied"
        assert output.read_bytes() == (search / "winner.patch").read_bytes()
