"""Compare logical AnnData slots independently of HDF5 chunks and compression."""

from collections.abc import Mapping

from .common import Difference


def compare(expected, actual):
    try:
        import anndata
        import numpy as np
        import pandas as pd
        from scipy import sparse
    except ImportError as exc:
        raise ValueError(f"the AnnData gate requires anndata in this interpreter ({exc})") from exc

    def check_array(left, right, location):
        a, b = np.asarray(left), np.asarray(right)
        if a.shape != b.shape or a.dtype != b.dtype:
            raise Difference(f"{location}: {a.shape} {a.dtype} vs {b.shape} {b.dtype}")
        if a.dtype.names:
            for name in a.dtype.names:
                check_array(a[name], b[name], f"{location}.{name}")
        elif a.dtype.hasobject:
            if a.ndim == 0:
                raise ValueError(f"{location}: unsupported object value {type(a.item()).__name__}")
            for index, (x, y) in enumerate(zip(a.flat, b.flat)):
                check(x, y, f"{location}[{index}]")
        else:
            # Bound the scratch space even for strided views. This preserves signed
            # zero and NaN representations as well as every finite numeric bit.
            chunk = max(1, 1024 * 1024 // max(1, a.dtype.itemsize))
            for start in range(0, a.size, chunk):
                end = start + chunk
                before, after = a.flat[start:end].tobytes(), b.flat[start:end].tobytes()
                if before != after:
                    offset = next(i for i, (x, y) in enumerate(zip(before, after)) if x != y)
                    index = start + offset // a.dtype.itemsize
                    raise Difference(f"{location}: flat element {index} differs ({a.flat[index]!r} vs {b.flat[index]!r})")

    def check(left, right, location):
        if left is None or right is None:
            if left is not right:
                raise Difference(f"{location}: present on only one side")
        elif isinstance(left, Mapping) or isinstance(right, Mapping):
            if not isinstance(left, Mapping) or not isinstance(right, Mapping):
                raise Difference(f"{location}: mapping type differs")
            if left.keys() != right.keys():
                raise Difference(f"{location}: keys differ {sorted(set(left) ^ set(right))!r}")
            for key in left:
                check(left[key], right[key], f"{location}.{key}")
        elif sparse.issparse(left) or sparse.issparse(right):
            if not (sparse.issparse(left) and sparse.issparse(right)):
                raise Difference(f"{location}: sparse vs dense")
            if left.format != right.format or left.shape != right.shape:
                raise Difference(f"{location}: {left.format} {left.shape} vs {right.format} {right.shape}")
            if left.format not in ("csr", "csc"):
                raise ValueError(f"{location}: unsupported sparse format {left.format}")
            a = left if left.has_sorted_indices else left.sorted_indices()
            b = right if right.has_sorted_indices else right.sorted_indices()
            for field in ("indptr", "indices", "data"):
                check_array(getattr(a, field), getattr(b, field), f"{location}.{field}")
        elif isinstance(left, pd.DataFrame) or isinstance(right, pd.DataFrame):
            if not (isinstance(left, pd.DataFrame) and isinstance(right, pd.DataFrame)):
                raise Difference(f"{location}: DataFrame type differs")
            try:
                pd.testing.assert_frame_equal(left, right, check_exact=True, check_dtype=True,
                                              check_index_type=True, check_column_type=True)
            except AssertionError as exc:
                raise Difference(f"{location}: {str(exc)[:600]}") from None
            # pandas treats signed zeros and the different NaN payloads as equal.
            for column, dtype in left.dtypes.items():
                if isinstance(dtype, np.dtype) and dtype.kind in "fc":
                    check_array(left[column].to_numpy(), right[column].to_numpy(), f"{location}.{column}")
        else:
            check_array(left, right, location)

    def read(path):
        try:
            return anndata.read_h5ad(path)
        # AnnData extensions can raise their own I/O or encoding exceptions.
        # A decoder failure must never be classified as a biological difference.
        except Exception as exc:
            raise ValueError(f"cannot read AnnData {path}: {exc}") from exc

    baseline, candidate = read(expected), read(actual)
    for name in ("obs", "var", "X", "obsm", "varm", "obsp", "varp", "uns"):
        check(getattr(baseline, name), getattr(candidate, name), name)
    # AnnData 0.13 also exposes X as layers[None].
    check({k: v for k, v in baseline.layers.items() if k is not None},
          {k: v for k, v in candidate.layers.items() if k is not None}, "layers")
    if (baseline.raw is None) != (candidate.raw is None):
        raise Difference("raw: present on only one side")
    if baseline.raw is not None:
        for name in ("X", "var", "varm"):
            check(getattr(baseline.raw, name), getattr(candidate.raw, name), f"raw.{name}")
    return {"observations": baseline.n_obs, "variables": baseline.n_vars}
