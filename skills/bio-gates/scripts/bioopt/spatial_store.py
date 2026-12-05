"""Compare local SpatialData Zarr stores, including non-Zarr GeoParquet payloads."""

import itertools
import json
import math

from . import columnar
from .common import Difference

METADATA = {".zgroup", ".zarray", ".zattrs", ".zmetadata", "zarr.json"}
MODALITIES = {"images", "labels", "points", "shapes", "tables", "table"}


def blocks(shape, itemsize):
    if not shape:
        yield ()
        return
    if any(size == 0 for size in shape):
        return
    capacity = max(1, 1024 * 1024 // max(8, itemsize))
    width = [1] * len(shape)
    for axis in reversed(range(len(shape))):
        width[axis] = min(shape[axis], capacity)
        capacity = max(1, capacity // width[axis])
    for start in itertools.product(*(range(0, n, w) for n, w in zip(shape, width))):
        yield tuple(slice(i, min(i + w, n)) for i, w, n in zip(start, width, shape))


def contents(directory):
    names = {}
    for p in directory.iterdir():
        if p.name in METADATA:
            continue
        if p.name.endswith(".parquet"):
            names[p.name] = "parquet"
        elif p.is_dir() and any((p / m).is_file() for m in (".zgroup", ".zarray", "zarr.json")):
            names[p.name] = "zarr"
        else:
            raise ValueError(f"unrecognized SpatialData payload: {p}")
    return names


def compare(expected, actual):
    import numpy as np
    import zarr
    # Read live metadata even when a stale consolidated index is present.
    options = {"use_consolidated": False} if int(zarr.__version__.split(".")[0]) >= 3 else {}
    roots = [zarr.open_group(str(p), mode="r", **options) for p in (expected, actual)]
    if not (contents(expected).keys() & MODALITIES or "spatialdata_attrs" in roots[0].attrs):
        raise ValueError("expected a SpatialData store with a modality or spatialdata_attrs")
    totals = {"arrays": 0, "elements": 0, "parquet_payloads": 0}

    def visit(a, b, path):
        where = str(path or ".")
        if json.dumps(dict(a.attrs), sort_keys=True) != json.dumps(dict(b.attrs), sort_keys=True):
            raise Difference(f"{where}: Zarr attributes or coordinate transformations differ")
        if isinstance(a, zarr.Array) != isinstance(b, zarr.Array):
            raise Difference(f"{where}: array/group type differs")
        if isinstance(a, zarr.Array):
            if a.shape != b.shape or a.dtype != b.dtype:
                raise Difference(f"{where}: array shape or dtype differs")
            dims = [getattr(getattr(v, "metadata", None), "dimension_names", None) for v in (a, b)]
            if dims[0] != dims[1]:
                raise Difference(f"{where}: dimension names differ")
            for region in blocks(a.shape, a.dtype.itemsize):
                x, y = (np.asarray(v[region]) for v in (a, b))
                if x.dtype.hasobject or x.dtype.kind == "T":
                    same = np.array_equal(x, y)
                else:
                    same = x.tobytes() == y.tobytes()
                if not same:
                    raise Difference(f"{where}: array values differ within {region}")
            totals["arrays"] += 1
            totals["elements"] += math.prod(a.shape)
            return
        left, right = contents(expected / path), contents(actual / path)
        if left != right:
            raise Difference(f"{where}: SpatialData element or payload names differ")
        for name, kind in left.items():
            child = f"{path}/{name}" if path else name
            if kind == "parquet":
                columnar.compare(expected / child, actual / child)
                totals["parquet_payloads"] += 1
            else:
                visit(a[name], b[name], child)

    visit(*roots, "")
    return totals
