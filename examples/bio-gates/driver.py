"""Frozen driver. The runner starts it in the revision being evaluated."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from bioopt.cli import main as bioopt


def main(action, fixture):
    with TemporaryDirectory() as directory:
        if action == "population":
            name = "chr22-population-frequencies.tsv"
            source = Path(fixture) / "reference" / name
            subprocess.run([sys.executable, "-B", "table_writer.py", str(source), str(Path(directory) / name)], check=True)
            return bioopt(["gate", "edge-suite", fixture, directory, "--case", "population"])
        output = Path(directory) / "result.tsv"
        subprocess.run([sys.executable, "-B", "table_writer.py", fixture, str(output)], check=True)
        if action == "gate":
            return bioopt(["gate", "table", fixture, str(output), "--key", "gene",
                           "--numeric", "log2FC", "--numeric", "padj"])
        if action != "measure":
            raise ValueError(f"unknown driver action {action!r}")
        print(json.dumps({"bytes": output.stat().st_size}))
        return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
