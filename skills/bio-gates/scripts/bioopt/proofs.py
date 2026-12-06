"""Positive controls and planted biological mistakes for the installed gate."""

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from . import anndata_gate, table, variants
from .common import Difference


def table_cases(root):
    def write(name, rows):
        path = root / (name + ".tsv")
        path.write_bytes(("gene\tlog2FC\tpadj\n" + "\n".join(rows) + "\n").encode())
        return path

    rows = ["001\t1.25\t0.01", "002\t-2\tNA"]
    baseline = write("baseline", rows)
    good = write("equivalent", [rows[1], "001\t1.2500\t1e-2"])
    faults = {
        "gene-value swap": write("swap", ["002\t1.25\t0.01", "001\t-2\tNA"]),
        "precision loss": write("precision", ["001\t1.25000000000000001\t0.01", rows[1]]),
        "missing gene": write("missing", rows[:1]),
        "missing value filled with zero": write("missing-value", [rows[0], "002\t-2\t0"]),
    }
    return partial(table.compare, keys=["gene"], numeric=["log2FC", "padj"]), baseline, good, faults


def vcf_cases(root, pre_normalized):
    chrom = "CAAAAAGTTCCGTACG"
    fasta = root / "reference.fa"
    fasta.write_bytes(f">chrT\n{chrom}\n".encode())
    (root / "reference.fa.fai").write_bytes(f"chrT\t{len(chrom)}\t6\t{len(chrom)}\t{len(chrom)+1}\n".encode())

    def write(name, rows):
        header = ('##fileformat=VCFv4.2\n'
                  f'##contig=<ID=chrT,length={len(chrom)}>\n'
                  '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
                  '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n')
        path = root / (name + ".vcf")
        path.write_bytes((header + "\n".join(rows) + "\n").encode())
        return path

    deletion = "chrT\t1\t.\tCA\tC\t.\tPASS\t.\tGT\t0/1"
    equivalent = deletion if pre_normalized else "chrT\t4\t.\tAA\tA\t.\tPASS\t.\tGT\t0/1"
    snp = "chrT\t9\t.\tT\tG\t.\tPASS\t.\tGT\t0|1"
    baseline = write("baseline", [deletion, snp])
    good = write("equivalent", [snp, equivalent])
    faults = {
        "coordinate off by one": write("coordinate", [deletion, snp.replace("\t9\t", "\t8\t")]),
        "lost genotype phase": write("phase", [deletion, snp.replace("0|1", "0/1")]),
        "duplicate record": write("duplicate", [deletion, snp, snp]),
    }
    check = partial(variants.compare, reference=None if pre_normalized else fasta, pre_normalized=pre_normalized)
    return check, baseline, good, faults


def anndata_cases(root):
    try:
        import anndata
        import numpy as np
        from scipy.sparse import csr_matrix
    except ImportError as exc:
        raise ValueError(f"the AnnData proof requires anndata in this interpreter ({exc})") from exc
    data = anndata.AnnData(csr_matrix([[0, 1, 0], [2, 0, 3], [0, 4, 0]], dtype=np.int32))
    data.obs_names = ["cell_A", "cell_B", "cell_C"]
    data.var_names = ["G001", "G002", "G003"]
    data.obsm["embedding"] = np.array([[1, 2], [2, 3], [3, 4]], dtype=np.float32)
    baseline, good = root / "baseline.h5ad", root / "equivalent.h5ad"
    data.write_h5ad(baseline)
    data.write_h5ad(good, compression="gzip")
    changed = data.copy()
    changed.X = data.X.T.tocsr()
    changed.write_h5ad(root / "transpose.h5ad")
    changed.X = data.X.astype(np.float32)
    changed.write_h5ad(root / "dtype.h5ad")
    changed.X = data.X.tocsc()
    changed.write_h5ad(root / "format.h5ad")
    changed = data.copy()
    del changed.obsm["embedding"]
    changed.write_h5ad(root / "embedding.h5ad")
    return anndata_gate.compare, baseline, good, {
        "square sparse transpose": root / "transpose.h5ad", "dtype change": root / "dtype.h5ad",
        "CSR to CSC": root / "format.h5ad", "missing embedding": root / "embedding.h5ad"}


def prove(kind, pre_normalized=False):
    with TemporaryDirectory(prefix="bioopt-proof-") as directory:
        root = Path(directory)
        if kind == "integration":
            from .spatial_proofs import integration_proof
            return integration_proof(root)
        if kind == "stochastic":
            from .spatial_proofs import stochastic_proof
            return stochastic_proof(root)
        if kind in ("parquet", "arrow", "spatialdata"):
            from .spatial_proofs import arrow_cases, spatial_cases
            check, baseline, good, faults = (spatial_cases if kind == "spatialdata" else arrow_cases)(root)
        elif kind == "vcf":
            check, baseline, good, faults = vcf_cases(root, pre_normalized)
        elif kind == "anndata":
            check, baseline, good, faults = anndata_cases(root)
        else:
            check, baseline, good, faults = table_cases(root)
        control = check(baseline, good)
        detected = {}
        for label, wrong in faults.items():
            try:
                check(baseline, wrong)
            except Difference as exc:
                detected[label] = str(exc)
            else:
                raise Difference(f"gate accepted planted fault {label!r}")
    return {"gate": kind, "positive_control": control, "detected": detected}
