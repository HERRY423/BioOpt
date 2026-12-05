"""Half-open BED set operations in reference order, without expanding bases."""

import gzip
import json
import sqlite3
from contextlib import closing

from .files import checksum, dump, new_directory, source_identity


class UnsortedBed(ValueError):
    """BED intervals are out of reference order."""


def reference_order(fai):
    contigs = {}
    with fai.open(encoding="utf-8-sig") as stream:
        for i, line in enumerate(stream):
            fields = line.rstrip("\r\n").split("\t")
            if (
                len(fields) < 2
                or not fields[0]
                or fields[0] in contigs
                or not fields[1].isascii()
                or not fields[1].isdigit()
                or int(fields[1]) <= 0
            ):
                raise ValueError(f"{fai}:{i + 1}: invalid reference name or length")
            contigs[fields[0]] = (i, int(fields[1]))
    if not contigs:
        raise ValueError(f"empty reference index: {fai}")
    return contigs


def bed_rows(path, order):
    opener = gzip.open if path.suffix.lower() in (".bgz", ".gz", ".bgzf") else open
    with opener(path, "rt", encoding="utf-8-sig") as stream:
        for i, line in enumerate(stream, 1):
            if not line.strip() or line.startswith(("#", "track ", "browser ")):
                continue
            cols = line.rstrip("\r\n").split("\t", 3)
            if len(cols) < 3 or cols[0] not in order:
                raise ValueError(f"{path}:{i}: invalid BED3 or unknown reference contig")
            rank, size = order[cols[0]]
            try:
                start, end = int(cols[1]), int(cols[2])
            except ValueError as exc:
                raise ValueError(f"{path}:{i}: invalid BED coordinates") from exc
            if not 0 <= start < end <= size:
                raise ValueError(f"{path}:{i}: interval is empty or outside {cols[0]}")
            yield rank, start, end


def union(rows):
    last = None
    prev_key = None
    for chrom, start, end in rows:
        key = (chrom, start)
        if prev_key is not None and key < prev_key:
            raise UnsortedBed("BED must be sorted by FASTA index order, then start")
        prev_key = key
        if last and last[0] == chrom and start <= last[2]:
            last = (chrom, last[1], max(last[2], end))
        else:
            if last:
                yield last
            last = (chrom, start, end)
    if last:
        yield last


def intersect(left, right):
    left, right = iter(left), iter(right)
    a, b = next(left, None), next(right, None)
    while a is not None and b is not None:
        if a[0] == b[0] and max(a[1], b[1]) < min(a[2], b[2]):
            yield a[0], max(a[1], b[1]), min(a[2], b[2])
        if (a[0], a[2]) <= (b[0], b[2]):
            a = next(left, None)
        else:
            b = next(right, None)
    # Enforce sortedness and bounds even after the last shared interval.
    for _ in left:
        pass
    for _ in right:
        pass


def write_bed(stream, rows, names):
    count = bases = 0
    for c, lo, hi in rows:
        stream.write(f"{names[c]}\t{lo}\t{hi}\n")
        bases += hi - lo
        count += 1
    return {"intervals": count, "bases": bases}


def canonical_bed(source, target, order):
    # Published masks and user strata sometimes use lexical rather than FASTA order.
    rows = bed_rows(source, order)
    try:
        with target.open("w", encoding="utf-8", newline="\n") as out:
            return write_bed(out, union(rows), list(order))
    except UnsortedBed:
        pass
    finally:
        rows.close()
    with closing(sqlite3.connect("")) as db, target.open("w", encoding="utf-8", newline="\n") as out:
        db.execute("CREATE TABLE bed(c INTEGER, lo INTEGER, hi INTEGER)")
        db.executemany("INSERT INTO bed VALUES (?,?,?)", bed_rows(source, order))
        return write_bed(out, union(db.execute("SELECT c,lo,hi FROM bed ORDER BY c,lo")), list(order))


def intersection(a, b, fai, out):
    order = reference_order(fai)
    with (
        new_directory(out) as staged,
        (staged / "regions.bed").open("w", encoding="utf-8", newline="\n") as f,
    ):
        return write_bed(f, intersect(union(bed_rows(a, order)), union(bed_rows(b, order))), list(order))


def scatter(bed, fai, shards, out, source=None):
    if not 1 <= shards <= 100000:
        raise ValueError("shards must be in [1, 100000]")
    order = reference_order(fai)
    names = list(order)
    with new_directory(out) as staged:
        canonical = staged / "union.bed"
        total = canonical_bed(bed, canonical, order)["bases"]
        if total == 0:
            raise ValueError("cannot scatter an empty target")
        n = min(shards, total)
        stream = bed_rows(canonical, order)
        current = next(stream)
        parts = []
        with closing(stream):
            for i in range(n):
                size = total // n + (i < total % n)
                ident = f"part-{i:06d}"
                path = staged / (ident + ".bed")
                remaining = size
                with path.open("w", encoding="utf-8", newline="\n") as f:
                    while remaining:
                        c, lo, hi = current
                        stop = min(hi, lo + remaining)
                        f.write(f"{names[c]}\t{lo}\t{stop}\n")
                        remaining -= stop - lo
                        current = (c, stop, hi) if stop < hi else next(stream, None)
                parts.append({"id": ident, "bases": size, "sha256": checksum(path)})
        canonical.unlink()
        manifest = {"schema": 1, "bases": total, "fai_sha256": checksum(fai), "parts": parts}
        if source is not None:
            manifest["source"] = source_identity(source)
        dump(staged / "shards.json", manifest)
    return {"bases": total, "shards": n}


def read_shards(directory, fai):
    data = json.loads((directory / "shards.json").read_bytes())
    if data.get("schema") != 1 or data.get("fai_sha256") != checksum(fai) or not data.get("parts"):
        raise ValueError("invalid shard manifest or reference index")
    for i, part in enumerate(data["parts"]):
        if part["id"] != f"part-{i:06d}":
            raise ValueError("invalid shard identity or order")
        bed = directory / (part["id"] + ".bed")
        if checksum(bed) != part["sha256"]:
            raise ValueError(f"shard BED digest mismatch: {bed}")
        yield part["id"], bed
