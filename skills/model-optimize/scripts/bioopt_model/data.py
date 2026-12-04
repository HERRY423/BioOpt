"""Create disjoint, fingerprinted partitions and read only the requested fold."""

import csv
import hashlib
import io
import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

FOLDS = ("train", "validation", "test")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode()


def atomic_bytes(path, data):
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


@contextmanager
def new_directory(destination):
    if destination.exists():
        raise ValueError(f"output directory already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".bioopt-model-") as scratch:
        staged = Path(scratch) / "output"
        staged.mkdir()
        yield staged
        staged.rename(destination)


def read_table(data, delimiter="\t"):
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True)
    header = next(reader, [])
    if not header or not all(header) or len(header) != len(set(header)):
        raise ValueError("expected a header with unique, nonempty column names")
    rows = []
    for fields in reader:
        if len(fields) != len(header):
            raise ValueError(f"line {reader.line_num}: expected {len(header)} fields, found {len(fields)}")
        rows.append(dict(zip(header, fields)))
    if not rows:
        raise ValueError("empty sample table")
    return header, rows


def identities(rows, id_column, group_column):
    ids = [row[id_column] for row in rows]
    groups = [row[group_column] for row in rows]
    if len(set(ids)) != len(ids) or any(not s.strip() for s in ids + groups):
        raise ValueError("sample IDs must be unique and both IDs and groups must be nonempty")
    return ids, groups


def split(source, output, id_column, group_column, seed, validation_groups, test_groups):
    data = source.read_bytes()
    header, rows = read_table(data, "," if source.suffix.lower() == ".csv" else "\t")
    if id_column not in header or group_column not in header:
        raise ValueError("the sample ID and grouping columns must both exist in the source")
    _, groups = identities(rows, id_column, group_column)
    all_groups = set(groups)
    if len(all_groups) < 3:
        raise ValueError("at least three distinct groups are required for train, validation and test")
    if validation_groups or test_groups:
        val, test = set(validation_groups), set(test_groups)
        if not val or not test or val & test or not (val | test) <= all_groups:
            raise ValueError("supply nonempty, known, disjoint validation and test groups")
    else:
        # Hashing group names makes membership independent of source row order.
        ordered = sorted(all_groups, key=lambda g: sha256(f"{seed}\0{g}".encode()))
        count = max(1, round(len(ordered) * 0.2))
        val, test = set(ordered[:count]), set(ordered[count:2 * count])
    partitions = {"train": all_groups - val - test, "validation": val, "test": test}
    if not partitions["train"]:
        raise ValueError("no training groups remain")
    manifest = {"version": 1, "id": id_column, "group": group_column, "source_sha256": sha256(data),
                "seed": seed, "assignment": "explicit" if validation_groups else "seeded", "folds": {}}
    with new_directory(output) as staged:
        for fold, members in partitions.items():
            path = staged / (fold + ".tsv")
            selected = [row for row in rows if row[group_column] in members]
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, header, delimiter="\t", lineterminator="\n")
                writer.writeheader()
                writer.writerows(selected)
            manifest["folds"][fold] = {"groups": sorted(members), "ids": [row[id_column] for row in selected],
                                       "rows": len(selected),
                                       "sha256": sha256(path.read_bytes())}
        (staged / "split.json").write_bytes(json_bytes(manifest))
    return manifest


def split_manifest(directory):
    data = (directory / "split.json").read_bytes()
    manifest = json.loads(data)
    if manifest.get("version") != 1 or set(manifest.get("folds", {})) != set(FOLDS):
        raise ValueError("invalid split manifest")
    used, samples = set(), set()
    for name in FOLDS:
        entry = manifest["folds"][name]
        members, ids = entry["groups"], entry["ids"]
        if not members or len(members) != len(set(members)) or used.intersection(members):
            raise ValueError(f"empty, repeated or overlapping groups in {name}")
        if not ids or len(set(ids)) != entry["rows"] or len(ids) != entry["rows"] or samples.intersection(ids):
            raise ValueError(f"empty, repeated or overlapping samples in {name}")
        used.update(members)
        samples.update(ids)
    return manifest, sha256(data)


def fold_bytes(directory, manifest, fold):
    data = (directory / (fold + ".tsv")).read_bytes()
    if sha256(data) != manifest["folds"][fold]["sha256"]:
        raise ValueError(f"SHA-256 mismatch for {fold} partition")
    return data


def fold_rows(data, manifest, fold):
    _, rows = read_table(data)
    ids, groups = identities(rows, manifest["id"], manifest["group"])
    entry = manifest["folds"][fold]
    if set(groups) != set(entry["groups"]) or ids != entry["ids"]:
        raise ValueError(f"{fold} rows or group membership differ from the split manifest")
    return rows
