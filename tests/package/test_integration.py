"""Validity and failure cases for the fixed-cohort integration diagnostic."""

import itertools
import json
from math import comb

import pytest
from bioopt.cli import main

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
from bioopt import integration
from bioopt.spatial_proofs import integration_proof


def test_conditional_batch_test_controls_false_rejections():
    # Enumerate every possible neighbourhood without replacement, including tied discrete tails.
    # For two batches the complementary count must not count as a second comparison.
    for sizes in ([9, 9], [6, 6, 6], [5, 7, 6]):
        k, alpha = 7, .15
        table = integration.batch_count_test(sizes, k, alpha)
        for center in range(len(sizes)):
            counts = list(sizes)
            counts[center] -= 1
            n = sum(counts)
            total, false = 0, 0
            for observed in itertools.product(*(range(min(x, k) + 1) for x in counts)):
                if sum(observed) != k:
                    continue
                ways = 1
                for count, draw in zip(counts, observed):
                    ways *= comb(count, draw)
                total += ways
                rejection = any(table[b, int(center == b), x] for b, x in enumerate(observed))
                false += ways * rejection
            assert total == comb(n, k)
            assert 0 < false / total <= alpha


def test_integration_cli_keeps_batch_and_biology_separate(tmp_path, capsys):
    proof = integration_proof(tmp_path)
    control = proof["control"]
    assert control["status"] == "pass" and len(control["strata"]) == 2
    assert len(control["sha256"]["metadata"]) == 64
    args = ["gate", "integration", str(tmp_path/"reference.npz"), str(tmp_path/"type-loss.npz"),
            "--config", str(tmp_path/"integration.json")]
    assert main(args) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert all(row["checks"] == {"mixing": True, "purity": False}
               for origin in receipt["strata"].values() for row in origin.values())
    meta = tmp_path/"metadata.npz"
    with np.load(meta) as z:
        data = dict(z)
    order = np.arange(len(data["ids"]))[::-1]
    np.savez(meta, **{key: val[order] for key, val in data.items()})
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out)["strata"] == receipt["strata"]
    for key, wrong in (("ids", np.roll(data["ids"], 1).astype("U1")),
                       ("labels", np.repeat("novel", len(order))), ("batches", data["labels"]),
                       ("batches", np.zeros(len(order)))):
        np.savez(meta, **{**data, key: wrong})
        assert main(args) == 2
        assert json.loads(capsys.readouterr().out)["status"] == "error"
    np.savez(meta, **data)
    np.savez(tmp_path/"type-loss.npz", ids=data["ids"], embedding=np.ones((len(order), 3)))
    assert main(args) == 2
    assert "coincide" in json.loads(capsys.readouterr().out)["detail"]


def test_integration_refuses_an_uninformative_null():
    for sizes, k in (([20], 5), ([4, 4], 7), ([4, 4], 1), ([99, 1], 5)):
        with pytest.raises(ValueError, match="not estimable"):
            integration.batch_count_test(sizes, k, .05)
