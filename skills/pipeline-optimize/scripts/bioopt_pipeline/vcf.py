"""Coalesce indexed reads and retain the original VCF record text at owned POS anchors."""

import gzip
import json
from pathlib import Path

from .files import checksum, dump, file_stamp, new_directory, source_identity
from .intervals import bed_rows, read_shards, reference_order, union


def index_path(path):
    for ext in (".csi", ".tbi"):
        index = Path(str(path) + ext)
        if index.is_file():
            return index
    raise ValueError(f"missing TBI or CSI index: {path}")


def windows(rows, gap, span):
    group = []
    for region in rows:
        if group and (
            region[0] != group[0][0]
            or region[1] - group[-1][2] > gap
            or region[2] - group[0][1] > span
            or len(group) >= 4096
        ):
            yield group
            group = []
        group.append(region)
    if group:
        yield group


def finish_index(path, order):
    import pysam

    pysam.tabix_index(str(path), preset="vcf", csi=any(length >= 2**29 for _, length in order.values()))


def header(path):
    lines = []
    with gzip.open(path, "rb") as stream:
        for line in stream:
            if not line.startswith(b"#"):
                break
            lines.append(line.rstrip(b"\r\n") + b"\n")
    if not lines or not lines[0].startswith(b"##fileformat=VCF") or not lines[-1].startswith(b"#CHROM\t"):
        raise ValueError(f"{path}: missing VCF header")
    return b"".join(lines)


def validate_reference(path, order):
    import pysam

    with pysam.VariantFile(str(path), index_filename=str(index_path(path))) as source:
        for name, details in source.header.contigs.items():
            if name not in order or details.length is not None and details.length != order[name][1]:
                raise ValueError(f"{path}: VCF header disagrees with reference for {name}")
    with pysam.TabixFile(str(path), index=str(index_path(path))) as tbx:
        if set(tbx.contigs) - order.keys():
            raise ValueError(f"{path}: VCF index contains contigs absent from reference")


def project(source, bed, fai, out, gap, span, source_lock=None):
    import pysam

    if gap < 0 or span < 1:
        raise ValueError("fetch gap must be nonnegative and max span positive")
    order = reference_order(fai)
    names = list(order)
    index = index_path(source)
    validate_reference(source, order)
    locked = json.loads(source_lock.read_bytes())["source"] if source_lock else None
    identity = source_identity(source, locked)
    stats = {"fetches": 0, "visited": 0, "records": 0}
    with new_directory(out) as staged:
        path = staged / "calls.vcf.gz"
        with pysam.TabixFile(str(source), index=str(index)) as tbx, pysam.BGZFile(str(path), "wb") as dest:
            present = set(tbx.contigs)
            dest.write(header(source))
            for group in windows(union(bed_rows(bed, order)), gap, span):
                chrom = names[group[0][0]]
                if chrom not in present:
                    continue
                cursor = 0
                stats["fetches"] += 1
                for line in tbx.fetch(chrom, group[0][1], group[-1][2]):
                    pos = int(line.split("\t", 2)[1]) - 1
                    stats["visited"] += 1
                    # Tabix can return an indel spanning the requested window from the left.
                    while cursor < len(group) and pos >= group[cursor][2]:
                        cursor += 1
                    if cursor == len(group):
                        break
                    if pos >= group[cursor][1]:
                        dest.write(line.encode("utf-8") + b"\n")
                        stats["records"] += 1
        if file_stamp(source) != identity["stamp"]:
            raise ValueError("source VCF changed during projection")
        finish_index(path, order)
        dump(
            staged / "projection.json",
            {
                **stats,
                "bed_sha256": checksum(bed),
                "fai_sha256": checksum(fai),
                "input_index_sha256": checksum(index),
                "source_sha256": identity["sha256"],
                "output_sha256": checksum(path),
            },
        )
    return stats


def gather(shards, parts, fai, out, part_list=None):
    import pysam

    order = reference_order(fai)
    fai_digest = checksum(fai)
    tasks = list(read_shards(shards, fai))
    expected = {name for name, _ in tasks}
    folders = {p.name: p for p in (parts.iterdir() if part_list is None else part_list) if p.is_dir()}
    if part_list is not None and len(folders) != len(part_list):
        raise ValueError("duplicate or missing projected shard directories")
    found = set(folders)
    if expected != found:
        raise ValueError(
            f"expected exactly the scatter shards; missing {expected - found}, extra {found - expected}"
        )
    plan = json.loads((shards / "shards.json").read_bytes())
    source_digest = plan.get("source", {}).get("sha256")
    records = fetches = visited = 0
    common_header = index_digest = previous = last_region = None
    with new_directory(out) as staged:
        output = staged / "calls.vcf.gz"
        with pysam.BGZFile(str(output), "wb") as dest:
            for ident, bed in tasks:
                folder = folders[ident]
                vcf = folder / "calls.vcf.gz"
                receipt = json.loads((folder / "projection.json").read_bytes())
                hdr = header(vcf)
                if common_header is None:
                    common_header, index_digest = hdr, receipt["input_index_sha256"]
                    source_digest = source_digest or receipt["source_sha256"]
                    dest.write(hdr)
                if (
                    hdr != common_header
                    or receipt["input_index_sha256"] != index_digest
                    or receipt["bed_sha256"] != checksum(bed)
                    or receipt["fai_sha256"] != fai_digest
                    or receipt["source_sha256"] != source_digest
                    or receipt["output_sha256"] != checksum(vcf)
                ):
                    raise ValueError(f"{ident}: shard inputs or VCF header differ")
                bounds = iter(union(bed_rows(bed, order)))
                interval = next(bounds, None)
                if interval is None or last_region and (interval[0], interval[1]) < last_region:
                    raise ValueError(f"{ident}: empty, overlapping or unordered ownership")
                count = 0
                with gzip.open(vcf, "rb") as src:
                    for line in src:
                        if line.startswith(b"#"):
                            continue
                        chrom, position, _ = line.split(b"\t", 2)
                        key = order[chrom.decode()][0], int(position) - 1
                        while interval and (interval[0], interval[2]) <= key:
                            last_region = interval[0], interval[2]
                            interval = next(bounds, None)
                        if (
                            not interval
                            or key[0] != interval[0]
                            or key[1] < interval[1]
                            or previous
                            and key < previous
                        ):
                            raise ValueError(f"{ident}: VCF record outside its shard or out of order")
                        previous = key
                        dest.write(line)
                        count += 1
                if interval:
                    last_region = interval[0], interval[2]
                for c, _, end in bounds:
                    last_region = c, end
                if count != receipt["records"]:
                    raise ValueError(f"{ident}: record count differs from projection")
                records += count
                fetches += receipt["fetches"]
                visited += receipt["visited"]
        finish_index(output, order)
        result = {
            "source_sha256": source_digest,
            "shards": len(tasks),
            "records": records,
            "fetches": fetches,
            "visited": visited,
        }
        dump(staged / "gather.json", result)
    return result
