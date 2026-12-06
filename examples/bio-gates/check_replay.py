"""Verify the public expression-table controls against a frozen package and its returned logs."""

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/auto-optimize/scripts"))
from autoopt import contract_sha256, fingerprints, read_config
from autoopt_equivalence import matches_platform, verify_logs
from autoopt_files import digest


# Independent expectations from the bundled search and held-out tables, including their last genes.
TABLES = {"gate": (4, "G004"), "heldout-gate-command": (5, "H014")}


def check_replay(package, folder, target, expect_fault=False):
    request = json.loads((package / "request.json").read_bytes())
    config = package / "workload/config.json"
    spec = read_config(config)
    receipt_path = folder / "verification.json"
    receipt = json.loads(receipt_path.read_bytes())
    seeds = spec["confirmation_seeds"]
    if (len(seeds) != 6 or len(set(seeds)) != len(seeds) or seeds != request["confirmation_seeds"]
            or not spec["gate_each_seed"] or receipt["check_seeds"] != dict.fromkeys(TABLES, seeds)):
        raise ValueError("expected both public controls on all six reserved seeds")
    if (digest(package / "revisions.pack") != request["pack_sha256"]
            or contract_sha256(config, spec, fingerprints(config, spec)) != request["contract_sha256"]
            or any(receipt.get(k) != request[k] for k in ("contract_sha256", "verification_id", "benchmark_host"))):
        raise ValueError("receipt or supplied files do not match the frozen search")
    env = receipt["environment"]
    if (receipt.get("verification_schema") != 2 or receipt.get("target") != target
            or target not in spec["equivalence"]["targets"] or not matches_platform(spec["equivalence"], target, env)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("host_sha256", ""))
            or receipt["host_sha256"] == request["benchmark_host"]):
        raise ValueError("deployment identity or platform mismatch")
    if (receipt["status"] != ("different" if expect_fault else "pass")
            or set(receipt["revisions"]) != {"baseline", "candidate"}):
        raise ValueError("unexpected deployment verdict or missing revision")

    passed = 0
    missing = []
    for side, revision in receipt["revisions"].items():
        broken = expect_fault and side == "candidate"
        status = "failed" if broken else "pass"
        if (revision["commit"] != request["revisions"][side] or revision["checks"] != dict.fromkeys(TABLES, status)
                or set(revision["check_runs"]) != set(TABLES)):
            raise ValueError(f"{side}: revision or checks differ from the expected control")
        for name, (rows, gene) in TABLES.items():
            records = revision["check_runs"][name]
            actual = [(r["seed"], r["status"]) for r in records]
            if actual != [(seed, status) for seed in (seeds[:1] if broken else seeds)]:
                raise ValueError(f"{side}/{name}: incomplete or unexpected attempts")
            expected = ({"status": "different", "detail": f"missing key {json.dumps([gene])}"} if broken
                        else {"status": "pass", "rows": rows, "columns": 4, "key": ["gene"]})
            for record in records:
                path = folder / side / name / f"{record['seed']}.stdout.log"
                output = json.loads(path.read_bytes())
                if any(output.get(k) != value for k, value in expected.items()):
                    raise ValueError(f"{side}/{name}/{record['seed']}: unexpected expression-table result")
                if broken:
                    missing.append(gene)
                else:
                    passed += 1
    verify_logs(receipt, folder, digest)
    return {"target": target, "system_release": env["system_release"], "architecture": env["architecture"],
            "python": env["python"], "status": receipt["status"], "passed": passed, "failed": len(missing),
            "missing_genes": missing, "verified_logs": 2 * (passed + len(missing)), "receipt_sha256": digest(receipt_path)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--receipt-dir", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--expect-fault", action="store_true")
    args = parser.parse_args()
    print(json.dumps(check_replay(args.package, args.receipt_dir, args.target, args.expect_fault)))
