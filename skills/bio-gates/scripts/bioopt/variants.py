"""Compare the multiset of complete normalized VCF records using disk-backed counts."""

from collections import Counter
from contextlib import closing
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from .common import Difference, open_text


def normalize(path, reference, output):
    args = ["--no-version", "--check-ref", "e", "-f", str(reference.resolve()),
            "-m", "-any", "-Ov", "-o", str(output), str(path.resolve())]
    executable = shutil.which("bcftools")
    if executable:
        process = subprocess.run([executable, "norm", *args], capture_output=True)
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


def read_header(lines, path):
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


def records(lines, path, width):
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
        yield "\t".join(fields)


def compare(expected, actual, reference=None, pre_normalized=False):
    if pre_normalized == (reference is not None):
        raise ValueError("choose an indexed reference FASTA or declare both VCFs pre-normalized")
    if reference is not None:
        for path in (reference, Path(str(reference) + ".fai")):
            if not path.is_file():
                raise ValueError(f"indexed reference FASTA required, missing {path}")
    with TemporaryDirectory(prefix="bioopt-vcf-") as directory:
        temporary = Path(directory)
        with closing(sqlite3.connect(temporary / "records.sqlite")) as counts:
            counts.execute("CREATE TABLE tally (record TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID")
            total = 0
            for path, sign in ((expected, 1), (actual, -1)):
                data = path
                if reference is not None:
                    data = temporary / ("expected.vcf" if sign == 1 else "actual.vcf")
                    normalize(path, reference, data)
                with open_text(data) as stream:
                    header = read_header(stream, path)
                    if sign == 1:
                        baseline_header = header
                    elif header != baseline_header:
                        raise Difference("VCF metadata, column names or sample order differ")
                    before = counts.total_changes
                    counts.executemany(
                        "INSERT INTO tally VALUES (?, ?) ON CONFLICT(record) DO UPDATE SET n=n+excluded.n",
                        ((line, sign) for line in records(stream, path, len(header[1]))))
                    if sign == 1:
                        total = counts.total_changes - before
            mismatch = counts.execute("SELECT record, n FROM tally WHERE n != 0 LIMIT 1").fetchone()
            if mismatch:
                record, delta = mismatch
                chrom, pos, _, ref, alt = record.split("\t", 5)[:5]
                side = "reference output" if delta > 0 else "candidate"
                raise Difference(f"{chrom}:{pos} {ref}>{alt}: {abs(delta)} extra copy/copies of a record in {side}")
    return {"records": total, "normalization": "pre-normalized" if pre_normalized else "bcftools norm"}
