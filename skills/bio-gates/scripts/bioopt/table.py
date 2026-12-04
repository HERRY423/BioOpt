"""Align records by exact identifiers and compare explicitly typed decimal columns."""

import csv
from decimal import Decimal, InvalidOperation

from .common import Difference, GZIP_SUFFIXES, open_text


def read_table(path, keys, numeric, delimiter):
    with open_text(path) as stream:
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        header = next(reader, [])
        if not header or not all(header) or len(header) != len(set(header)):
            raise ValueError(f"{path}: expected a header with unique, nonempty column names")
        missing = set(keys).union(numeric).difference(header)
        if missing:
            raise ValueError(f"{path}: missing declared columns {sorted(missing)}")
        rows = {}
        for fields in reader:
            where = f"{path}, line {reader.line_num}"
            if len(fields) != len(header):
                raise ValueError(f"{where}: expected {len(header)} fields, found {len(fields)}")
            row = dict(zip(header, fields))
            key = tuple(row[name] for name in keys)
            if not all(key) or key in rows:
                raise ValueError(f"{where}: empty or duplicate key {key!r}")
            for name in numeric:
                value = row[name]
                if value in ("", "NA", "NaN", "."):
                    continue
                try:
                    number = Decimal(value)
                except InvalidOperation:
                    raise ValueError(f"{where}: invalid number {value!r} in {name!r}") from None
                if not number.is_finite():
                    raise ValueError(f"{where}: nonfinite value {value!r} in {name!r}")
                row[name] = number
            rows[key] = row
    return header, rows


def compare(expected, actual, keys, numeric=(), delimiter=None):
    if not keys or len(set(keys)) != len(keys) or set(keys).intersection(numeric):
        raise ValueError("provide distinct text key columns, separate from numeric columns")
    if delimiter is None:
        name = expected.with_suffix("") if expected.suffix.lower() in GZIP_SUFFIXES else expected
        delimiter = "csv" if name.suffix.lower() == ".csv" else "tsv"
    sep = {"csv": ",", "tsv": "\t"}[delimiter]
    columns, baseline = read_table(expected, keys, numeric, sep)
    other, candidate = read_table(actual, keys, numeric, sep)
    if set(columns) != set(other):
        raise Difference(f"column names differ: {columns!r} vs {other!r}")
    for key, row in baseline.items():
        if key not in candidate:
            raise Difference(f"missing key {key!r}")
        for name in columns:
            if row[name] != candidate[key][name]:
                raise Difference(f"key {key!r}, column {name!r}: {row[name]!r} vs {candidate[key][name]!r}")
    if len(baseline) != len(candidate):
        extra = next(key for key in candidate if key not in baseline)
        raise Difference(f"unexpected key {extra!r}")
    return {"rows": len(baseline), "columns": len(columns), "key": list(keys)}
