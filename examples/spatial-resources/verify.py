"""Frozen gate driver; create fresh predictions from the candidate for every seed."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    tree, spec = map(Path, sys.argv[1:])
    config = spec / "gate.json"
    seeds = json.loads(config.read_text())["seeds"]
    with TemporaryDirectory() as output:
        subprocess.run([sys.executable, str(tree / "workload.py"), str(spec / "cells.parquet"),
                        "--out", output, "--seed", *map(str, seeds)], check=True)
        return subprocess.call([sys.executable, "-m", "bioopt", "gate", "stochastic", str(spec / "reference"),
                                output, "--config", str(config)])


if __name__ == "__main__":
    raise SystemExit(main())
