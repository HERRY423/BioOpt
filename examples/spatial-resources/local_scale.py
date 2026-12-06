"""Check sampled local Moran on a synthetic sparse chain through the public gate."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

import numpy as np
from bioopt.stochastic import LocalMoran, compare, read_graph


def proof(sites, anchors, rare_anchors=None):
    if not 2 <= sites or not 1 <= anchors <= sites:
        raise ValueError("request at least two sites and between one and N anchors")
    seeds = [11, 23, 37, 41, 53]
    rule = {"max_delta": 1e-12, "max_sites": anchors, "sample_seed": 173}
    metadata = {}
    if rare_anchors is not None:
        if not 1 <= rare_anchors < anchors:
            raise ValueError("rare-region budget must leave at least one anchor in each region")
        rule.pop("max_sites")
        rule["region_sites"] = {"rare": rare_anchors, "main": anchors - rare_anchors}
        metadata["regions"] = np.where(np.arange(sites) < max(1, sites // 1000), "rare", "main")
    width = len(str(sites - 1))
    ids = np.char.zfill(np.arange(sites).astype(f"U{width}"), width)
    edges = np.arange(sites - 1)
    with TemporaryDirectory() as folder:
        root = Path(folder)
        base, candidate = root / "base", root / "candidate"
        base.mkdir()
        candidate.mkdir()
        np.savez(root / "graph.npz", ids=ids, edges=np.column_stack([edges, edges + 1]), **metadata)
        cfg = root / "config.json"
        cfg.write_text(json.dumps({"graph": "graph.npz", "metrics": {"local_moran": rule}, "seeds": seeds}))
        for seed in seeds:
            x = np.random.default_rng(seed).normal(size=sites)
            np.savez(base / f"seed-{seed}.npz", ids=ids, signal=x)
            np.savez(candidate / f"seed-{seed}.npz", ids=ids[::-1], signal=2 * x[::-1] + 3)
        start = time.perf_counter()
        checked = compare(base, candidate, cfg)
        seconds = time.perf_counter() - start
        if rare_anchors is None:
            local = LocalMoran(*read_graph(root / "graph.npz"), rule)
        else:
            names, graph, regions = read_graph(root / "graph.npz", with_regions=True)
            local = LocalMoran(names, graph, rule, regions)
        z = x - x.mean()
        s = local.sites
        left, right = np.maximum(s - 1, 0), np.minimum(s + 1, sites - 1)
        lag = np.where(s == 0, z[right], np.where(s == sites - 1, z[left], .5 * (z[left] + z[right])))
        expected = z[s] * lag / z.var()
        error = float(np.max(np.abs(local.values(x) - expected)))
        if checked["status"] != "pass" or error > rule["max_delta"]:
            raise ValueError("the sparse chain comparison or its direct formula disagreed")
        return {"synthetic_chain_sites": sites, "edges": len(edges), "full_gate_seconds": seconds,
                "direct_formula_max_error": error, "receipt": checked}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sites", type=int, default=1_000_000)
    parser.add_argument("--anchors", type=int, default=4096)
    parser.add_argument("--rare-anchors", type=int, help="reserve this many anchors for the first 0.1% of sites")
    args = parser.parse_args()
    print(json.dumps(proof(args.sites, args.anchors, args.rare_anchors), indent=2))
