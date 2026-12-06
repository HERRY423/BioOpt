"""Run a paired, process-measured Parquet search and write its dashboard."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parents[1] / "skills/auto-optimize/scripts/autoopt.py"


def write_data(spec, rows):
    rng = np.random.default_rng(41)
    writer = None
    try:
        for left in range(0, rows, 32768):
            row = np.arange(left, min(left + 32768, rows), dtype=np.int64)
            spots = (row % 1024).astype(np.int32)
            values = {"spot": spots, "signal": (spots % 32)*8 + (spots // 32)*3 + (row // 1024) % 5}
            for col in range(8):
                values[f"channel_{col}"] = rng.integers(0, 65536, len(row), dtype=np.int32)
            table = pa.table(values)
            if writer is None:
                writer = pq.ParquetWriter(spec / "cells.parquet", table.schema, compression="snappy")
            writer.write_table(table)
    finally:
        if writer is not None:
            writer.close()
    grid = np.arange(1024).reshape(32, 32)
    horizontal = np.column_stack([grid[:, :-1].ravel(), grid[:, 1:].ravel()])
    vertical = np.column_stack([grid[:-1].ravel(), grid[1:].ravel()])
    np.savez(spec / "graph.npz", ids=[f"spot-{i:04d}" for i in grid.flat], edges=np.vstack([horizontal, vertical]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--rows", type=int, default=1048576)
    parser.add_argument("--evict-input", action="store_true", help="request Linux per-file cache eviction before each measurement")
    args = parser.parse_args()
    if args.rows < 1024:
        parser.error("--rows must cover all 1024 spots")
    root = args.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    spec, run = root / "spec", root / "run"
    spec.mkdir()
    write_data(spec, args.rows)
    seeds = [11, 23, 37, 41, 53, 67, 79, 83]
    rules = {"ari": {"min": 1}, "nmi": {"min": 1}, "knn": {"min": 1, "k": 8},
             "boundary": {"min": 1}, "moran": {"max_delta": 0}, "hotspot": {"fraction": 0.1, "min": 1},
             "local_moran": {"max_delta": 0}}
    (spec / "gate.json").write_text(json.dumps({"graph": "graph.npz", "seeds": seeds, "metrics": rules}))
    shutil.copyfile(HERE / "verify.py", spec / "verify.py")
    subprocess.run([sys.executable, "-B", str(HERE / "workload.py"), str(spec / "cells.parquet"),
                    "--out", str(spec / "reference"), "--seed", *map(str, seeds)], check=True)
    config = {"metric": "peak_rss_bytes", "direction": "min", "seeds": [11, 23, 37], "max_trials": 1,
              "resources": {"collect": ["wall_seconds", "peak_rss_bytes", "read_bytes", "write_bytes"]},
              "benchmark": ["{python}", "{tree}/workload.py", "{spec}/cells.parquet", "--seed", "{seed}"],
              "gate": ["{python}", "{spec}/verify.py", "{tree}", "{spec}"],
              "files": ["verify.py", "gate.json", "graph.npz", "reference", "cells.parquet"]}
    if args.evict_input:
        with (spec / "cells.parquet").open("rb") as input_file:
            os.fsync(input_file.fileno())
        config["resources"]["evict_files"] = ["cells.parquet"]
    (spec / "config.json").write_text(json.dumps(config, indent=2))
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    def action(*argv):
        return subprocess.run([sys.executable, str(RUNNER), "--run", str(run), *map(str, argv)],
                              env=env, check=True, stdout=subprocess.DEVNULL)

    action("init", "--file", HERE / "aggregate.py", "--file", HERE / "workload.py", "--config", spec / "config.json")
    action("baseline")
    action("start", "--category", "IO", "--idea", "Project two Parquet columns and aggregate in bounded batches")
    shutil.copyfile(HERE / "streaming.py", run / "A1/aggregate.py")
    subprocess.run(["git", "-C", str(run / "A1"), "add", "aggregate.py"], check=True)
    subprocess.run(["git", "-C", str(run / "A1"), "-c", "user.name=BioOpt Example",
                    "-c", "user.email=example@example.invalid", "-c", "commit.gpgSign=false", "commit", "-qm",
                    "Stream projected Parquet columns"], check=True)
    action("score")
    action("finish")
    print(run / "final/final-report.md")
    print(run / "final/dashboard.html")


if __name__ == "__main__":
    main()
