"""Strict biological contracts, error reporting and checksum-verified acquisition."""

import gzip
import io
import json
from pathlib import Path
import shutil

import pytest

from bioopt import anndata_gate, fixtures, proofs, variants
from bioopt.cli import main
from bioopt.common import Difference


def command(capsys, *args, code=0):
    assert main([str(arg) for arg in args]) == code
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == {0: "pass", 1: "different", 2: "error"}[code]
    return result


def test_keyed_table_preserves_identifiers_and_decimal_precision(tmp_path, capsys):
    expected = tmp_path / "counts.csv.gz"
    with gzip.open(expected, "wt", encoding="utf-8-sig", newline="") as stream:
        stream.write('sample,gene,count,note\r\ns,001,9007199254740993,"a,b"\r\nt,001,NA,x\r\n')
    actual = tmp_path / "out"
    text = 'gene,sample,note,count\n001,t,x,NA\n001,s,"a,b",9007199254740993.0\n'
    args = ("gate", "table", expected, actual, "--key", "sample", "--key", "gene", "--numeric", "count")
    actual.write_text(text, encoding="utf-8")
    assert command(capsys, *args)["rows"] == 2
    for candidate in (text.replace("993.0", "992"), text.replace("001", "1"),
                      text.replace("NA", "."), text.replace('"a,b"', '"A,B"')):
        actual.write_text(candidate, encoding="utf-8")
        assert command(capsys, *args, code=1)["detail"]
    renamed = tmp_path / "previous.csv.tsv.gz"
    renamed.write_bytes(gzip.compress(b"gene\tcount\n001\t3\n"))
    command(capsys, "gate", "table", renamed, renamed, "--key", "gene", "--numeric", "count")


@pytest.mark.parametrize("content", [
    "", "gene\tgene\nA\tB\n", "gene\tx\n\t1\n", "gene\tx\nA\t1\nA\t2\n",
    "gene\tx\nA\t1\textra\n", "gene\tx\nA\tbad\n", "gene\tx\nA\tInfinity\n",
])
def test_invalid_table_is_a_check_error(tmp_path, capsys, content):
    path = tmp_path / "result.tsv"
    path.write_text(content, encoding="utf-8")
    command(capsys, "gate", "table", path, path, "--key", "gene", "--numeric", "x", code=2)


def test_shipped_fixtures_and_corrupt_cache(tmp_path, capsys, monkeypatch):
    manifest = command(capsys, "fixture", "list")["fixtures"]
    assert manifest["de-search"]["split"] == "search" and manifest["de-holdout"]["split"] == "holdout"
    for identifier in ("de-search", "de-holdout"):
        row = command(capsys, "fixture", "fetch", identifier, "--dir", tmp_path)
        assert row["sha256"] == manifest[identifier]["sha256"]
        command(capsys, "fixture", "verify", identifier, row["path"])
    monkeypatch.setattr(fixtures, "urlopen", lambda *a, **kw: pytest.fail("unexpected network access"))
    command(capsys, "fixture", "fetch", "de-search", "--dir", tmp_path)
    corrupt = tmp_path / "de-search.tsv"
    corrupt.write_bytes(b"partial")
    command(capsys, "fixture", "fetch", "de-search", "--dir", tmp_path, code=1)
    assert corrupt.read_bytes() == b"partial"
    other = tmp_path / "new"
    command(capsys, "fixture", "fetch", "de-search", "--dir", other, "--source", corrupt, code=1)
    assert list(other.iterdir()) == []
    command(capsys, "fixture", "verify", "unknown", corrupt, code=2)


def test_fixture_remote_fallback_commits_only_registered_bytes(tmp_path, monkeypatch):
    entry = fixtures.entry_for("de-search")
    expected = (fixtures.DATA / entry["filename"]).read_bytes()
    monkeypatch.setattr(fixtures, "entry_for", lambda _: dict(entry, bundled=False, urls=["https://a", "https://b"]))
    responses = iter([b"truncated", expected])
    monkeypatch.setattr(fixtures, "urlopen", lambda *a, **kw: io.BytesIO(next(responses)))
    outcome = fixtures.fetch("remote", tmp_path)
    assert Path(outcome["path"]).read_bytes() == expected and outcome["source"] == "https://b"
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize(("args", "faults"), [
    (["prove", "table"], 4), (["prove", "vcf", "--pre-normalized"], 3), (["prove", "anndata"], 4),
])
def test_installed_proofs(capsys, args, faults):
    if "anndata" in args:
        pytest.importorskip("anndata")
    result = command(capsys, *args)
    assert result["positive_control"] and len(result["detected"]) == faults


def test_vcf_real_left_alignment_and_reference_mismatch(tmp_path, capsys):
    if not shutil.which("bcftools"):
        pytest.importorskip("pysam.bcftools")
    check, baseline, shifted, _ = proofs.vcf_cases(tmp_path, pre_normalized=False)
    assert check(baseline, shifted) == {"records": 2, "normalization": "bcftools norm"}
    with pytest.raises(Difference):
        variants.compare(baseline, shifted, pre_normalized=True)
    snp = "chrT\t9\t.\tT\tG\t.\tPASS\t.\tGT\t0|1"
    original = baseline.read_text(encoding="utf-8")
    baseline.write_text(original.replace(snp, snp.replace("\tG\t", "\tG,A\t").replace("0|1", "1|2")), encoding="utf-8")
    biallelic = [snp.replace("0|1", "1|0"), snp.replace("\tG\t", "\tA\t")]
    shifted.write_text(original.replace(snp, "\n".join(biallelic)), encoding="utf-8")
    assert check(baseline, shifted)["records"] == 3
    result = command(capsys, "prove", "vcf")
    assert len(result["detected"]) == 3
    bad = original.replace("\tT\tG\t", "\tC\tG\t").encode()
    shifted.write_bytes(bad)
    command(capsys, "gate", "vcf", baseline, shifted, "--reference", tmp_path / "reference.fa", code=2)


def test_anndata_invalid_encoding_is_an_error(tmp_path, capsys):
    ad = pytest.importorskip("anndata")
    import h5py
    import numpy as np
    output = tmp_path / "unknown.h5ad"
    ad.AnnData(np.ones((2, 2))).write_h5ad(output)
    with h5py.File(output, "r+") as doc:
        doc["X"].attrs["encoding-type"] = "unknown-encoding"
    assert "cannot read AnnData" in command(capsys, "gate", "anndata", output, output, code=2)["detail"]


def test_vcf_checks_sample_identity_annotation_multiplicity_and_headers(tmp_path, capsys):
    _, baseline, _, _ = proofs.vcf_cases(tmp_path, pre_normalized=True)
    data = baseline.read_bytes().replace(b"\tPASS\t.\t", b"\tPASS\tDP=2;AN=4\t")
    baseline.write_bytes(data)
    actual = tmp_path / "calls.vcf.gz"
    args = ("gate", "vcf", baseline, actual, "--pre-normalized")
    actual.write_bytes(gzip.compress(data.replace(b"DP=2;AN=4", b"AN=4;DP=2")))
    command(capsys, *args)
    for change in (data.replace(b"DP=2", b"DP=22"), data.replace(b"\tS1\n", b"\tS2\n"),
                   data.replace(b"chrT", b"T"), data.replace(b"0|1", b"1|0"),
                   data.replace(b"length=16", b"length=17")):
        actual.write_bytes(gzip.compress(change))
        command(capsys, *args, code=1)
    for invalid in (data.split(b"#CHROM")[0], data + b"malformed\n",
                    data.replace(b"VCFv4.2", b"VCFvbroken"), b"##fileformat=VCFv4.2\n" + data):
        actual.write_bytes(gzip.compress(invalid))
        command(capsys, *args, code=2)
    actual.write_bytes(b"not gzip")
    command(capsys, *args, code=2)


def test_anndata_checks_metadata_and_all_result_slots(tmp_path):
    ad = pytest.importorskip("anndata")
    import numpy as np
    import pandas as pd
    from scipy.sparse import csr_matrix

    data = ad.AnnData(csr_matrix([[0, 2], [3, 0]], dtype="int32"))
    data.obs["batch"] = pd.Categorical(["a", "b"], ordered=True)
    data.var["n"] = np.array([2, 1], dtype="int32")
    data.obsm["embedding"] = np.array([[1., 2.], [3., -0.0]])
    data.layers["counts"] = data.X.copy()
    data.obsp["graph"] = data.X.copy()
    data.varm["weights"] = np.arange(4).reshape(2, 2)
    data.varp["links"] = data.X.copy()
    data.uns["settings"] = {"alpha": 0.25}
    data.raw = data.copy()
    reference, actual = tmp_path / "ref.h5ad", tmp_path / "out.h5ad"
    data.write_h5ad(reference)
    data.write_h5ad(actual, compression="gzip")
    assert anndata_gate.compare(reference, actual) == {"observations": 2, "variables": 2}
    for slot in ("obs", "var", "obsm", "varm", "layers", "obsp", "varp", "uns", "raw"):
        mutated = data.copy()
        if slot == "obs":
            mutated.obs["batch"] = mutated.obs["batch"].cat.as_unordered()
        elif slot == "var":
            mutated.var["n"] = mutated.var["n"].astype("int64")
        elif slot == "obsm":
            mutated.obsm["embedding"][1, 1] = 0.0
        elif slot == "raw":
            mutated.raw = None
        else:
            mapping = getattr(mutated, slot)
            del mapping[{"layers": "counts", "obsp": "graph", "varm": "weights",
                         "varp": "links", "uns": "settings"}[slot]]
        mutated.write_h5ad(actual)
        with pytest.raises(Difference, match=slot):
            anndata_gate.compare(reference, actual)
