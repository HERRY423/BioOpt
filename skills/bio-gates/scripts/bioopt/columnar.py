"""Compare logical Arrow rows while streaming across independent storage batches."""

import math
import re
from contextlib import ExitStack

from .common import Difference

BATCH = 8192


def parts(path):
    if not path.is_dir():
        return [path]
    files = []
    for entry in path.iterdir():
        if entry.name in {"_metadata", "_common_metadata", "_SUCCESS"}:
            continue
        if not entry.is_file() or entry.suffix != ".parquet":
            raise ValueError(f"unsupported entry in flat Parquet dataset: {entry}")
        files.append(entry)
    if not files:
        raise ValueError(f"empty Parquet dataset: {path}")
    # Dask writes part.0.parquet ... part.10.parquet in numerical order.
    return sorted(files, key=lambda p: ([int(s) if i % 2 else s for i, s in
                                         enumerate(re.split(r"(\d+)", p.name))], p.name))


def open_part(path, stack):
    import pyarrow as pa
    import pyarrow.parquet as pq
    with path.open("rb") as stream:
        magic = stream.read(6)
    if magic.startswith(b"PAR1"):
        reader = stack.enter_context(pq.ParquetFile(path))
        return reader.schema_arrow, reader.iter_batches(batch_size=BATCH, use_threads=False)
    source = stack.enter_context(pa.memory_map(str(path), "r"))
    if magic == b"ARROW1":
        reader = pa.ipc.open_file(source)
        return reader.schema, (reader.get_batch(i) for i in range(reader.num_record_batches))
    reader = pa.ipc.open_stream(source)
    return reader.schema, iter(reader)


def open_rows(path, outer):
    paths = iter(parts(path))
    stack = outer.enter_context(ExitStack())
    schema, initial = open_part(next(paths), stack)

    def batches():
        yield from initial
        stack.close()
        for part in paths:
            with ExitStack() as ctx:
                other, batch = open_part(part, ctx)
                if not schema.equals(other, check_metadata=True):
                    raise ValueError(f"inconsistent Arrow schema or metadata in {part}")
                yield from batch

    return schema, (b for b in batches() if b.num_rows)


def same_items(pa, a, b):
    return a.equals(b) or (len(a) == len(b) and all(same_value(pa, x, y) for x, y in zip(a, b)))


def same_value(pa, a, b):
    # Keep Arrow scalar precision, including sub-microsecond times inside lists.
    if a.equals(b):
        return True
    if not a.is_valid or not b.is_valid:
        return False
    if pa.types.is_floating(a.type):
        return math.isnan(a.as_py()) and math.isnan(b.as_py())
    if pa.types.is_dictionary(a.type):
        return ((not a.type.ordered or same_items(pa, a.dictionary, b.dictionary))
                and same_value(pa, a.value, b.value))
    if pa.types.is_struct(a.type):
        return all(same_value(pa, a[i], b[i]) for i in range(a.type.num_fields))
    if pa.types.is_union(a.type):
        return a.type_code == b.type_code and same_value(pa, a.value, b.value)
    # List, list-view, fixed-size list and map scalars expose their child array.
    if isinstance(getattr(a, "values", None), pa.Array):
        return same_items(pa, a.values, b.values)
    return False


def compare(expected, actual):
    import numpy as np
    import pyarrow as pa
    rows = 0
    with ExitStack() as stack:
        schema, left = open_rows(expected, stack)
        other, right = open_rows(actual, stack)
        if not schema.equals(other, check_metadata=True):
            raise Difference("Arrow field types, names, order, nullability or metadata differ")
        a, b = next(left, None), next(right, None)
        i = j = 0
        while a is not None and b is not None:
            count = min(BATCH, a.num_rows - i, b.num_rows - j)
            for col, field in enumerate(schema):
                x, y = a.column(col).slice(i, count), b.column(col).slice(j, count)
                if pa.types.is_dictionary(field.type) and field.type.ordered and not same_items(pa, x.dictionary, y.dictionary):
                    raise Difference(f"ordered dictionary differs at row {rows}, column {field.name}")
                if not x.equals(y):
                    if pa.types.is_floating(field.type) and x.is_null().equals(y.is_null()):
                        if np.array_equal(x.to_numpy(zero_copy_only=False), y.to_numpy(zero_copy_only=False),
                                          equal_nan=True):
                            continue
                    for at in range(count):
                        if not same_value(pa, x[at], y[at]):
                            raise Difference(f"Arrow value differs at row {rows + at}, column {field.name}")
            rows += count
            i, j = i + count, j + count
            if i == a.num_rows:
                a, i = next(left, None), 0
            if j == b.num_rows:
                b, j = next(right, None), 0
        if a is not None or b is not None:
            raise Difference(f"Arrow row counts differ after {rows} matching rows")
    return {"rows": rows, "columns": len(schema)}
