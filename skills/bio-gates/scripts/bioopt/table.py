"""Compare keyed tables on disk, retaining exact decimal and identifier semantics."""

import csv
import json
import sqlite3
from contextlib import closing
from decimal import Decimal, DecimalException, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

from .common import Difference, GZIP_SUFFIXES, open_text


def number(value, allow_nonfinite):
    if value in ("", "NA", ".", "NaN") or allow_nonfinite and value.lower() == "nan":
        return None
    try:
        n = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"invalid number {value!r}") from None
    if not n.is_finite() and not (allow_nonfinite and n.is_infinite()):
        raise ValueError(f"nonfinite value {value!r}")
    return n


def store(db, table, path, keys, numeric, delimiter, allow_nonfinite):
    db.execute(f"CREATE TABLE {table}(id TEXT PRIMARY KEY, fields TEXT NOT NULL) WITHOUT ROWID")
    with open_text(path) as stream:
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        header = next(reader, [])
        if not header or not all(header) or len(header) != len(set(header)):
            raise ValueError(f"{path}: expected a header with unique, nonempty column names")
        if set(keys).union(numeric).difference(header):
            raise ValueError(f"{path}: missing declared columns")
        def rows():
            for fields in reader:
                if len(fields) != len(header):
                    raise ValueError(f"{path}, line {reader.line_num}: wrong field count")
                row = dict(zip(header, fields))
                key = [row[k] for k in keys]
                if not all(key):
                    raise ValueError(f"{path}, line {reader.line_num}: empty identifier in {key!r}")
                for name in numeric:
                    number(row[name], allow_nonfinite)
                yield json.dumps(key), json.dumps(row)
        try:
            db.executemany(f"INSERT INTO {table} VALUES (?, ?)", rows())
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"{path}, line {reader.line_num}: duplicate key") from exc
    return header


def compare(expected, actual, keys, numeric=(), delimiter=None, *, atol="0", rtol="0", allow_nonfinite=False,
            correlation_column=None, min_correlation=None, fdr_column=None, fdr_threshold="0.05", min_jaccard=None):
    if not keys or len(set(keys)) != len(keys) or set(keys).intersection(numeric):
        raise ValueError("provide distinct text key columns, separate from numeric columns")
    try:
        atol, rtol, cutoff = (Decimal(str(v)) for v in (atol, rtol, fdr_threshold))
        if not all(v.is_finite() and v >= 0 for v in (atol, rtol, cutoff)) or cutoff > 1:
            raise ValueError("invalid nonnegative tolerances or FDR threshold")
    except DecimalException as exc:
        raise ValueError("invalid decimal tolerance") from exc
    if (atol or rtol) and not numeric:
        raise ValueError("numeric tolerances require declared numeric columns")
    for column, bound, minimum in [(correlation_column, min_correlation, -1), (fdr_column, min_jaccard, 0)]:
        if (column is None) != (bound is None) or (column and (column not in numeric or not minimum <= bound <= 1)):
            raise ValueError("each semantic column needs a declared numeric column and a valid bound")
    if correlation_column and correlation_column == fdr_column:
        raise ValueError("effect and FDR columns must differ")
    if delimiter is None:
        name = expected.with_suffix("") if expected.suffix.lower() in GZIP_SUFFIXES else expected
        delimiter = "csv" if name.suffix.lower() == ".csv" else "tsv"
    sep = {"csv": ",", "tsv": "\t"}[delimiter]
    n = both = either = count = 0
    mx = my = xx = yy = xy = Decimal(0)
    with TemporaryDirectory(prefix="bioopt-table-") as tmp, closing(sqlite3.connect(Path(tmp)/"rows.db")) as db:
        columns = store(db, "ref", expected, keys, numeric, sep, allow_nonfinite)
        other = store(db, "candidate", actual, keys, numeric, sep, allow_nonfinite)
        if set(columns) != set(other):
            raise Difference(f"column names differ: {columns!r} vs {other!r}")
        for key, left, right in db.execute("SELECT ref.id, ref.fields, candidate.fields FROM ref LEFT JOIN candidate USING(id)"):
            if right is None:
                raise Difference(f"missing key {key}")
            a, b = json.loads(left), json.loads(right)
            count += 1
            for col in columns:
                same = a[col] == b[col]
                if col in numeric:
                    x, y = number(a[col], allow_nonfinite), number(b[col], allow_nonfinite)
                    if x is None or y is None:
                        same = same or (allow_nonfinite and a[col].lower() == b[col].lower() == "nan")
                    elif col == fdr_column:
                        if not (0 <= x <= 1 and 0 <= y <= 1):
                            raise ValueError(f"invalid FDR at {key}")
                        both += x <= cutoff and y <= cutoff
                        either += x <= cutoff or y <= cutoff
                        same = True
                    elif not x.is_finite() or not y.is_finite():
                        same = x == y
                    elif col == correlation_column:
                        n += 1
                        dx, dy = x - mx, y - my
                        mx, my = mx + dx/n, my + dy/n
                        xx, yy, xy = xx + dx*(x-mx), yy + dy*(y-my), xy + dx*(y-my)
                        same = True
                    else:
                        same = x == y or ((atol or rtol) and abs(x-y) <= atol + rtol*abs(x))
                if not same:
                    raise Difference(f"key {key}, column {col!r}: {a[col]!r} vs {b[col]!r}")
        extra = db.execute("SELECT candidate.id FROM candidate LEFT JOIN ref USING(id) WHERE ref.id IS NULL LIMIT 1").fetchone()
        if extra:
            raise Difference(f"unexpected key {extra[0]}")
    result = {"rows": count, "columns": len(columns), "key": list(keys)}
    if correlation_column:
        if n < 2 or xx <= 0 or yy <= 0:
            raise ValueError("effect correlation requires nonconstant finite paired values")
        result["pearson"] = float(xy / (xx*yy).sqrt())
        if result["pearson"] < min_correlation:
            raise Difference(f"effect correlation {result['pearson']} below {min_correlation}")
    if fdr_column:
        result["significant_jaccard"] = both / either if either else 1.0
        if result["significant_jaccard"] < min_jaccard:
            raise Difference(f"significant set Jaccard {result['significant_jaccard']} below {min_jaccard}")
    return result
