"""Compare the multiset of complete normalized VCF records using disk-backed counts."""

import hashlib
from collections import Counter
from decimal import Decimal, InvalidOperation
from contextlib import closing
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from .common import Difference, open_text


def normalize(path, reference, output, atomize=False, normalizer="auto"):
    def native_path(p):
        if normalizer == "wsl":
            converted = subprocess.run(["wsl.exe", "--exec", "wslpath", "-a", str(p.resolve())],
                                       capture_output=True, text=True)
            if converted.returncode or not converted.stdout.strip():
                raise ValueError(f"WSL could not translate {p}: {converted.stderr.strip()}")
            return converted.stdout.strip()
        return str(p.resolve())
    args = ["--no-version", "--check-ref", "e", "-f", native_path(reference), "-m", "-any",
            *(["--atomize"] if atomize else []), "-Oz", "-o", native_path(output), native_path(path)]
    executable = shutil.which("bcftools")
    if normalizer == "wsl" or executable:
        prefix = ["wsl.exe", "--exec", "bcftools"] if normalizer == "wsl" else [executable]
        process = subprocess.run([*prefix, "norm", *args], capture_output=True)
        if process.returncode:
            raise ValueError(f"bcftools norm failed for {path}: {process.stderr.decode(errors='replace').strip()}")
    else:
        try:
            from pysam import bcftools, SamtoolsError
        except ImportError as exc:
            raise ValueError("normalization requires bcftools on PATH or pysam in this interpreter") from exc
        try:
            bcftools.norm(*args, catch_stdout=False)
        except SamtoolsError as exc:
            raise ValueError(f"bcftools norm failed for {path}: {exc}") from exc


FIXED = ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]


def read_header(lines, path, semantic=False, reference=None):
    metadata = Counter()
    first = next(lines, "").rstrip("\r\n")
    if not re.fullmatch(r"##fileformat=VCFv[0-9]+\.[0-9]+", first):
        raise ValueError(f"{path}: missing VCF fileformat on the first line")
    metadata[first] += 1
    for line in lines:
        line = line.rstrip("\r\n")
        if line.startswith("##fileformat="):
            raise ValueError(f"{path}: duplicate VCF fileformat declaration")
        if line.startswith("##"):
            if semantic and (line.startswith(("##GATKCommandLine=", "##commandline=", "##commandLine="))
                             or reference is not None and line.startswith("##reference=")):
                continue
            if not line.startswith(("##fileDate=", "##source=", "##bcftools_")):
                metadata[line] += 1
            continue
        header = line.split("\t")
        if header[:8] != FIXED or (len(header) > 8 and (len(header) < 10 or header[8] != "FORMAT")):
            break
        samples = header[9:]
        if len(samples) != len(set(samples)) or not all(samples):
            raise ValueError(f"{path}: empty or duplicate sample name")
        return metadata, header
    raise ValueError(f"{path}: missing or malformed #CHROM header")


def numeric_qual(value):
    try:
        q = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid QUAL") from exc
    if not q.is_finite() or q < 0:
        raise ValueError("QUAL must be a nonnegative finite number or .")
    if q == 0:
        return "0"
    sign, digits, exponent = q.as_tuple()
    digits = "".join(map(str, digits))
    return digits.rstrip("0") + "e" + str(exponent + len(digits) - len(digits.rstrip("0")))


def canonical_format(fields):
    names = fields[8].split(":")
    if len(set(names)) != len(names) or not all(names):
        raise ValueError("empty or duplicate FORMAT field")
    order = sorted(range(len(names)), key=lambda i: (names[i] != "GT", names[i]))
    fields[8] = ":".join(names[i] for i in order)
    for j in range(9, len(fields)):
        vals = fields[j].split(":")
        if len(vals) > len(names) or not all(vals):
            raise ValueError("invalid FORMAT sample width")
        vals += ["."] * (len(names) - len(vals))
        if "GT" in names:
            i = names.index("GT")
            gt = vals[i]
            if "|" not in gt and "/" in gt:
                alleles = gt.split("/")
                if not all(a == "." or a.isascii() and a.isdigit() for a in alleles):
                    raise ValueError("invalid unphased GT")
                vals[i] = "/".join(sorted(alleles))
        fields[j] = ":".join(vals[i] for i in order)


def records(lines, path, width, semantic=False):
    for row, line in enumerate(lines, 1):
        fields = line.rstrip("\r\n").split("\t")
        if (len(fields) != width or not all(fields) or fields[0].startswith("#")
                or not fields[1].isascii() or not fields[1].isdigit()):
            raise ValueError(f"{path}: malformed VCF record {row}")
        # FILTER and INFO are unordered. Preserve FORMAT and its sample values
        # together, including allele order, phasing, missingness and annotations.
        fields[6] = ";".join(sorted(fields[6].split(";")))
        info = fields[7].split(";")
        keys = [entry.partition("=")[0] for entry in info]
        if not all(keys) or len(keys) != len(set(keys)):
            raise ValueError(f"{path}: empty or duplicate INFO key in record {row}")
        fields[7] = ";".join(sorted(info))
        if semantic:
            if fields[5] != ".":
                fields[5] = numeric_qual(fields[5])
            if width > 8:
                canonical_format(fields)
        key = hashlib.sha256("\t".join(fields).encode()).digest()
        yield key, f"{fields[0][:64]}:{fields[1]} {fields[3][:24]}>{fields[4][:24]}", row


def compare(expected, actual, reference=None, pre_normalized=False, *, mode="strict", atomize=False, normalizer="auto"):
    if pre_normalized == (reference is not None):
        raise ValueError("choose an indexed reference FASTA or declare both VCFs pre-normalized")
    if (atomize or normalizer != "auto") and reference is None:
        raise ValueError("atomization and WSL normalization require an indexed reference")
    if reference is not None:
        for path in (reference, Path(str(reference) + ".fai")):
            if not path.is_file():
                raise ValueError(f"indexed reference FASTA required, missing {path}")
    with TemporaryDirectory(prefix="bioopt-vcf-") as directory:
        temporary = Path(directory)
        with closing(sqlite3.connect(temporary / "records.sqlite")) as counts:
            counts.execute("CREATE TABLE tally (record BLOB PRIMARY KEY, locus TEXT, first_row INTEGER, n INTEGER) WITHOUT ROWID")
            total = 0
            for path, sign in ((expected, 1), (actual, -1)):
                data = path
                if reference is not None:
                    data = temporary / ("expected.vcf.gz" if sign == 1 else "actual.vcf.gz")
                    normalize(path, reference, data, atomize, normalizer)
                with open_text(data) as stream:
                    header = read_header(stream, path, mode == "semantic", reference)
                    if sign == 1:
                        baseline_header = header
                    elif header != baseline_header:
                        raise Difference("VCF metadata, column names or sample order differ")
                    before = counts.total_changes
                    counts.executemany(
                        "INSERT INTO tally VALUES (?, ?, ?, ?) ON CONFLICT(record) DO UPDATE SET n=n+excluded.n",
                        ((*rec, sign) for rec in records(stream, path, len(header[1]), mode == "semantic")))
                    if sign == 1:
                        total = counts.total_changes - before
            mismatch = counts.execute("SELECT locus, n, first_row FROM tally WHERE n != 0 LIMIT 1").fetchone()
            if mismatch:
                locus, delta, row = mismatch
                side = "reference output" if delta > 0 else "candidate"
                raise Difference(f"{locus}: {abs(delta)} extra copy/copies of a record in {side} (first seen at row {row})")
    return {"records": total, "normalization": "pre-normalized" if pre_normalized else "bcftools norm"}
