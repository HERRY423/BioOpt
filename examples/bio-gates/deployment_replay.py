"""Prepare a public table optimization for a second machine to verify."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

from bioopt import fixtures


EXAMPLE = Path(__file__).resolve().parent
RUNNER = EXAMPLE.parents[1] / "skills/auto-optimize/scripts/autoopt.py"


def prepare(folder, targets, fault_platform=None, fault_arch=None):
    folder = folder.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    workload = folder / "workload"
    workload.mkdir()
    run = folder / "run"
    spec = json.loads((EXAMPLE / "config.json").read_text())
    spec.update(confirmation_seeds=[101, 103, 107, 109, 113, 127], gate_each_seed=True,
                equivalence={"mode": "tolerant", "targets": list(targets), "target_platforms": targets})
    config = workload / "config.json"
    config.write_bytes((json.dumps(spec, indent=2) + "\n").encode())
    shutil.copyfile(EXAMPLE / "driver.py", workload / "driver.py")
    for name in ("de-search", "de-holdout"):
        fixtures.fetch(name, workload)

    def command(*args):
        proc = subprocess.run([sys.executable, str(RUNNER), "--run", str(run), *map(str, args)],
                              check=True, capture_output=True, text=True)
        return json.loads(proc.stdout)

    command("init", "--file", EXAMPLE/"table_writer.py", "--config", config)
    command("baseline")
    active = command("start", "--idea", "omit redundant quotes around expression fields")["active"]["id"]
    tree = run / active
    path = tree / "table_writer.py"
    writer = path.read_text().replace("csv.QUOTE_ALL", "csv.QUOTE_MINIMAL")
    if fault_arch or fault_platform:
        # Known incorrect demonstration: drop the last gene on the designated target.
        writer = writer.replace("import csv", "import csv\nimport platform")
        predicate = f"sys.platform == {fault_platform!r}" if fault_platform else f"platform.machine().lower() == {fault_arch.lower()!r}"
        writer = writer.replace('writer.writerows(csv.reader(src, delimiter="\\t"))',
                                'rows = list(csv.reader(src, delimiter="\\t"))\n'
                                f'        writer.writerows(rows[:-1] if {predicate} else rows)')
    path.write_bytes(writer.encode())
    subprocess.run(["git", "-C", str(tree), "-c", "user.name=BioOpt", "-c", "user.email=example@example.invalid",
                    "-c", "commit.gpgSign=false", "commit", "-qam", "Reduce expression table quoting"], check=True)
    if not command("score")["trials"][-1]["kept"]:
        raise ValueError("the search did not retain the serialization candidate")
    state = command("finish")
    if not state["paired"]["confirmed"] or not state["heldout"]["confirmed"] or (run/"winner.patch").exists():
        raise ValueError("expected confirmed output-byte savings pending deployment verification")
    return command("export-verification", "--out", folder/"package", "--include-inputs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target", required=True, nargs=3, action="append", metavar=("NAME", "PLATFORM", "ARCH"))
    fault = parser.add_mutually_exclusive_group()
    fault.add_argument("--fault-on-platform", choices=["win32", "linux", "darwin"])
    fault.add_argument("--fault-on-architecture")
    args = parser.parse_args()
    targets = {name: {"platform": os_name, "architecture": arch} for name, os_name, arch in args.target}
    print(json.dumps(prepare(args.out, targets, args.fault_on_platform, args.fault_on_architecture)))
