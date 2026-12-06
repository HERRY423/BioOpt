import json

import pytest
from bioopt.cli import main

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
pytest.importorskip("sklearn")
from bioopt import stochastic


def test_proof_and_undefined_interval(tmp_path, capsys):
    assert main(["prove", "stochastic"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert all(c["passed"] for c in result["positive_control"].values())
    assert len(result["detected"]) == 7 and not any(c["passed"] for c in result["detected"].values())
    assert not result["local_fault"]["local_moran"]["passed"] and result["local_fault"]["hotspot"]["passed"]
    reversed_signal = result["reversed_signal"]
    assert reversed_signal["moran"]["passed"] and reversed_signal["boundary"]["passed"]
    assert not reversed_signal["hotspot"]["passed"] and reversed_signal["hotspot"]["bound"] == 0
    spec = tmp_path / "config.json"
    for seeds in ([1, 1, 2], [1, 2, 3]):
        spec.write_text(json.dumps({"seeds": seeds, "metrics": {"ari": {"min": 0.8}}}))
        assert main(["gate", "stochastic", str(tmp_path), str(tmp_path), "--config", str(spec)]) == 2
        assert json.loads(capsys.readouterr().out)["status"] == "error"


def test_bad_seed_tail_fails_even_when_median_passes(tmp_path, capsys):
    a, b, cfg = tmp_path/"a", tmp_path/"b", tmp_path/"cfg.json"
    a.mkdir()
    b.mkdir()
    labels = [0, 0, 0, 1, 1, 1]
    ids = np.array(list("abcdef"))
    cfg.write_text(json.dumps({"seeds": list(range(8)), "confidence": 0.95,
                               "metrics": {"ari": {"min": 0.9}, "nmi": {"min": 0.9}}}))
    for s in range(8):
        name = f"seed-{s}.npz"
        np.savez(a/name, ids=ids, labels=labels)
        np.savez(b/name, ids=ids[::-1], labels=labels if s else [1, 0, 1, 0, 1, 0])
    args = ["gate", "stochastic", str(a), str(b), "--config", str(cfg)]
    assert main(args) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["order_statistic"] == 1 and data["metrics"]["ari"]["median"] == 1
    assert data["metrics"]["ari"]["bound"] < 0.9 and not data["metrics"]["nmi"]["passed"]
    (b/"seed-2.npz").unlink()
    assert main(args) == 2
    np.savez(b/"seed-2.npz", ids=list("abcdee"), labels=labels)
    assert main(args) == 2


def test_exact_neighbors_with_distance_ties_and_duplicate_positions():
    a = np.array([[0, 0], [0, 0], [1, 0], [-1, 0], [0, 1], [0, -1]], dtype=float)
    b = a[[3, 0, 2, 1, 4, 5]]
    def oracle(points, i, k):
        return set(sorted((j for j in range(len(points)) if j != i),
                          key=lambda j: (((points[i]-points[j])**2).sum(), j))[:k])
    for k in (1, 2, 4, 5):
        expected = np.mean([len(oracle(a, i, k) & oracle(b, i, k)) / k for i in range(len(a))])
        assert stochastic.knn_overlap(a, b, k) == pytest.approx(expected)
    with pytest.raises(ValueError, match="smaller"):
        stochastic.knn_overlap(a, a, len(a))


def test_spatial_alignment_weights_and_degenerate_signal(tmp_path):
    path = tmp_path / "graph.npz"
    np.savez(path, ids=list("dbca"), edges=[[3, 1], [1, 2], [2, 0]], weights=[1., 1., 1.])
    ids, graph = stochastic.read_graph(path)
    assert ids.tolist() == list("abcd")
    y = np.array([0., 0., 1., 1.])
    assert stochastic.moran(y, graph) == pytest.approx(1/3)
    assert stochastic.boundary(y, 9-y, graph) == 1
    assert stochastic.boundary(y, np.array([0, 1, 1, 1]), graph) == 0
    with pytest.raises(ValueError, match="constant"):
        stochastic.moran(np.ones(4), graph)
    np.savez(path, ids=list("abc"), edges=[[0, 2], [2, 0]])
    with pytest.raises(ValueError, match="duplicate"):
        stochastic.read_graph(path)


def test_hotspot_cutoff_ties_use_all_observation_ids():
    signal = np.array([0, 1, 2, 2, 3])
    moved = np.array([2, 1, 0, 2, 3])
    assert stochastic.hotspot_overlap(signal, moved, .4) == .5
    with pytest.raises(ValueError, match="no localized hotspot"):
        stochastic.hotspot_overlap(signal, np.ones(5), .4)


def test_region_budgets_align_with_graph_and_keep_full_neighborhoods(tmp_path):
    n = 19
    ids = np.array([f"id-{i:02}" for i in range(n)])
    edges = np.column_stack([np.arange(17), np.arange(1, 18)])
    w = np.linspace(.5, 1, len(edges))
    labels = np.array(["a"] * 14 + ["b"] * 5)
    z = np.random.default_rng(55).normal(size=n)
    rule = {"region_sites": {"a": 3, "b": 12}, "sample_seed": 53}
    oracle = stochastic.LocalMoran(ids, (*edges.T, w), {}).values(z)
    for order in (np.arange(n), np.random.default_rng(1).permutation(n)):
        np.savez(tmp_path/"graph.npz", ids=ids[order], regions=labels[order],
                 edges=np.argsort(order)[edges[::-1]], weights=w[::-1])
        obs, graph, regions = stochastic.read_graph(tmp_path/"graph.npz", with_regions=True)
        sampled = stochastic.LocalMoran(obs, graph, rule, regions)
        assert sampled.values(z) == pytest.approx(oracle[sampled.sites])
        assert sampled.coverage["regions"]["b"] == {"total": 5, "eligible_sites": 4, "sites": 4, "isolates": 1}
        if order[0] == 0:
            digest = sampled.coverage["site_ids_sha256"]
        else:
            assert sampled.coverage["site_ids_sha256"] == digest
    for bad, error in (({**rule, "region_sites": {"a": 5}}, "every frozen region"),
                       ({**rule, "region_sites": {"a": 1, "b": 1, "c": 1}}, "nonisolated")):
        tag = regions.copy()
        if "c" in bad["region_sites"]:
            tag[-1] = "c"
        with pytest.raises(ValueError, match=error):
            stochastic.LocalMoran(obs, graph, bad, tag)
    config = tmp_path/"config.json"
    for bad in ({"max_sites": 1, **rule}, {**rule, "region_sites": {"a": 0}}, {"region_sites": {"a": 1}}):
        config.write_text(json.dumps({"seeds": list(range(8)), "graph": "graph.npz",
                                     "metrics": {"local_moran": {"max_delta": 0, **bad}}}))
        with pytest.raises(ValueError):
            stochastic.read_config(config)
