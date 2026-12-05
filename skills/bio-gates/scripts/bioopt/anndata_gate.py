"""Compare AnnData HDF5 and Zarr slots without loading both annotated matrices."""

from contextlib import ExitStack, closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .common import Difference
from .spatial_store import blocks


def plain(value):
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    if hasattr(value, "tolist"):
        return plain(value.tolist())
    return value


def typed_equal(a, b):
    # Keep heterogeneous sequence members typed, including strings resembling numbers.
    if type(a) != type(b):
        return False
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(typed_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(typed_equal(a[k], b[k]) for k in a)
    return a == b


def exact_array(x, y, string=False):
    import numpy as np
    x, y = np.asarray(x), np.asarray(y)
    if x.shape != y.shape or not string and x.dtype != y.dtype:
        return False
    if x.dtype.names:
        return all(exact_array(x[name], y[name]) for name in x.dtype.names)
    if string or x.dtype.hasobject or x.dtype.kind == "T":
        return typed_equal(plain(x), plain(y))
    return x.tobytes() == y.tobytes()


def rules_for(config):
    if config is None:
        raise ValueError("semantic AnnData comparison requires a frozen --config")
    rules = json.loads(config.read_text(encoding="utf-8-sig"))
    fields = {"numeric": {"atol", "rtol", "sparse_layout"}, "pca": {"atol", "rtol"},
              "hvg": {"min_jaccard"}, "clusters": {"min_ari", "min_nmi"}, "knn": {"k", "min"}}
    if not isinstance(rules, dict) or not rules:
        raise ValueError("map AnnData slot paths to explicit semantic rules")
    for path, rule in rules.items():
        if not isinstance(rule, dict) or rule.get("kind") not in fields:
            raise ValueError(f"unknown rule for {path}")
        kind = rule["kind"]
        keys = set(rule) - {"kind"}
        if keys - fields[kind] or fields[kind] - keys - {"sparse_layout"}:
            raise ValueError(f"invalid options for {path} {kind}")
        for name in keys:
            v = rule[name]
            if name == "sparse_layout":
                valid = type(v) is bool
            elif name == "k":
                valid = type(v) is int and v > 0
            else:
                valid = type(v) in (int, float) and math.isfinite(v) and (
                    v >= 0 if name in ("atol", "rtol") else (-1 if name == "min_ari" else 0) <= v <= 1)
            if not valid:
                raise ValueError(f"invalid {name} at {path}")
        parts = path.split("/")
        logical = parts[1:] if parts[:1] == ["raw"] else parts
        if logical != ["X"] and not (len(logical) == 2 and logical[0] in
                {"obs", "var", "obsm", "varm", "obsp", "varp", "layers", "uns"}):
            raise ValueError(f"rules must name individual logical AnnData slots: {path}")
        # Never permit a tolerant rule to redefine sample/gene identifiers or table axes.
        if path.startswith(("/", ".")) or any(part in ("", ".", "..") for part in path.split("/")):
            raise ValueError(f"invalid AnnData slot {path}")
    return rules


def sparse_parts(node):
    import numpy as np
    from scipy.sparse import csr_matrix, csc_matrix
    rowwise = plain(node.attrs["encoding-type"]) == "csr_matrix"
    shape = tuple(node.attrs["shape"])
    size = shape[0 if rowwise else 1]
    ptr, index, data = (node[k] for k in ("indptr", "indices", "data"))
    if (len(ptr.shape) != 1 or ptr.shape[0] != size+1 or int(ptr[0]) != 0 or
            int(ptr[-1]) != index.shape[0] or index.shape != data.shape or len(data.shape) != 1):
        raise ValueError("invalid AnnData sparse pointers")
    for start in range(0, size, 1024):
        pointers = np.asarray(ptr[start:min(size, start+1024)+1])
        if np.any(pointers[1:] < pointers[:-1]):
            raise ValueError("nonmonotonic sparse pointers")
        offset = 0
        while offset < len(pointers)-1:
            stop = max(offset+1, int(np.searchsorted(pointers, int(pointers[offset])+131072, side="right"))-1)
            low, high = int(pointers[offset]), int(pointers[stop])
            indices = np.asarray(index[low:high])
            if len(indices) and (indices.min() < 0 or indices.max() >= shape[1 if rowwise else 0]):
                raise ValueError("out-of-range AnnData sparse index")
            dims = (stop-offset, shape[1]) if rowwise else (shape[0], stop-offset)
            cls = csr_matrix if rowwise else csc_matrix
            matrix = cls((np.asarray(data[low:high]), indices, pointers[offset:stop+1] - low), shape=dims)
            matrix.sort_indices()
            yield start+offset, matrix, rowwise
            offset = stop


def sparse_compare(a, b, where, rule):
    import numpy as np
    if (tuple(a.attrs["shape"]) != tuple(b.attrs["shape"]) or a["data"].dtype != b["data"].dtype
            or a.attrs["encoding-type"] != b.attrs["encoding-type"] and not rule.get("sparse_layout")):
        raise Difference(f"{where}: sparse shape, dtype or layout differs")
    if not rule.get("sparse_layout"):
        for k in ("indices", "indptr"):
            if a[k].dtype != b[k].dtype or a[k].shape != b[k].shape:
                raise Difference(f"{where}: sparse index dtype or shape differs")
        # Compare pointer boundaries first so both streaming generators slice alike.
        for region in blocks(a["indptr"].shape, a["indptr"].dtype.itemsize):
            if not exact_array(a["indptr"][region], b["indptr"][region]):
                raise Difference(f"{where}: sparse pointers differ")
        for (_, x, _), (_, y, _) in zip(sparse_parts(a), sparse_parts(b)):
            same = numerically_close(x.data, y.data, rule).all() if rule else exact_array(x.data, y.data)
            if not exact_array(x.indices, y.indices) or not same:
                raise Difference(f"{where}: sparse indices or values differ")
        return
    dtype = a["data"].dtype
    with TemporaryDirectory(prefix="bioopt-sparse-") as temp, closing(sqlite3.connect(Path(temp)/"coords.db")) as db:
        for table, node in [("ref", a), ("candidate", b)]:
            db.execute(f"CREATE TABLE {table} (r INTEGER, c INTEGER, v BLOB, PRIMARY KEY(r,c)) WITHOUT ROWID")
            for start, matrix, rowwise in sparse_parts(node):
                matrix.sum_duplicates()
                coo = matrix.tocoo()
                db.executemany(f"INSERT INTO {table} VALUES (?,?,?)", (
                    (int(r)+(start if rowwise else 0), int(c)+(0 if rowwise else start), v.tobytes())
                    for r,c,v in zip(coo.row,coo.col,coo.data)))
        rows = db.execute("SELECT r,c,ref.v,candidate.v FROM ref LEFT JOIN candidate USING(r,c) UNION ALL "
                          "SELECT r,c,NULL,candidate.v FROM candidate LEFT JOIN ref USING(r,c) WHERE ref.v IS NULL")
        zero = np.zeros(1, dtype=dtype).tobytes()
        while True:
            batch = rows.fetchmany(8192)
            if not batch:
                break
            x, y = [np.frombuffer(b"".join(row[i] or zero for row in batch), dtype=dtype) for i in (2,3)]
            if not numerically_close(x, y, rule).all():
                raise Difference(f"{where}: sparse numeric values exceed tolerance")


def numerically_close(x, y, rule):
    import numpy as np
    if not rule["rtol"] and not rule["atol"]:
        return (x == y) | (np.isnan(x) & np.isnan(y))
    # Evaluate candidate relative to the frozen reference. Preserve large integer distinctions.
    wide = np.clongdouble if np.iscomplexobj(x) else np.longdouble
    return np.isclose(y.astype(wide), x.astype(wide), rtol=rule["rtol"], atol=rule["atol"], equal_nan=True)


def nullable_compare(a, b, where, rule):
    import numpy as np
    for node in (a, b):
        if set(node.keys()) != {"values", "mask"}:
            raise ValueError(f"{where}: nullable values and mask required")
        if node["mask"].dtype.kind != "b" or node["values"].shape != node["mask"].shape:
            raise ValueError(f"{where}: invalid nullable mask")
    x, y = a["values"], b["values"]
    string = a.attrs["encoding-type"] == "nullable-string-array"
    if x.shape != y.shape or (not string and x.dtype != y.dtype):
        raise Difference(f"{where}: nullable shape or dtype differs")
    if rule and (rule["kind"] != "numeric" or x.dtype.kind not in "iufc"):
        raise ValueError(f"{where}: expected a numeric nullable column")
    for region in blocks(x.shape, max(x.dtype.itemsize, 1)):
        mask = np.asarray(a["mask"][region])
        if not np.array_equal(mask, b["mask"][region]):
            raise Difference(f"{where}: missing value positions differ")
        left, right = np.asarray(x[region])[~mask], np.asarray(y[region])[~mask]
        same = numerically_close(left, right, rule).all() if rule else exact_array(left, right, string)
        if not same:
            raise Difference(f"{where}: observed nullable values differ")


def semantic(a, b, rule, where):
    import numpy as np
    import anndata as ad
    kind = rule["kind"]
    if kind == "clusters":
        from sklearn.metrics import adjusted_rand_score, normalized_mutual_info_score
        reader = getattr(ad, "io", ad).read_elem
        left, right = [np.asarray(reader(v)) for v in (a, b)]
        if left.ndim != 1 or left.shape != right.shape or len(left) < 2:
            raise ValueError(f"{where}: expected two label vectors")
        scores = {"ari": float(adjusted_rand_score(left, right)),
                  "nmi": float(normalized_mutual_info_score(left, right))}
        if any(v < rule["min_"+k] for k, v in scores.items()):
            raise Difference(f"{where}: cluster scores below threshold {scores}")
        return scores
    if not hasattr(a, "shape") or not hasattr(b, "shape") or a.shape != b.shape or a.dtype != b.dtype:
        raise Difference(f"{where}: shape or dtype differs")
    if kind == "knn":
        from .stochastic import knn_overlap
        if len(a.shape) != 2:
            raise ValueError(f"{where}: expected embedding")
        value = knn_overlap(np.asarray(a[:]), np.asarray(b[:]), rule["k"])
        if value < rule["min"]:
            raise Difference(f"{where}: kNN overlap {value} below threshold")
        return {"knn": value}
    if kind == "pca":
        if len(a.shape) != 2 or a.dtype.kind != "f":
            raise ValueError(f"{where}: expected floating PCA scores")
        plus = np.ones(a.shape[1], dtype=bool)
        minus = plus.copy()
    both = either = 0
    for region in blocks(a.shape, a.dtype.itemsize):
        x, y = np.asarray(a[region]), np.asarray(b[region])
        if kind == "hvg":
            if x.ndim != 1 or x.dtype.kind != "b":
                raise ValueError(f"{where}: HVG requires a boolean vector")
            both += np.count_nonzero(x & y)
            either += np.count_nonzero(x | y)
        elif kind == "pca":
            if not np.isfinite(x).all() or not np.isfinite(y).all():
                raise ValueError(f"{where}: nonfinite PCA scores")
            plus[region[1]] &= numerically_close(x, y, rule).all(axis=0)
            minus[region[1]] &= numerically_close(-x, y, rule).all(axis=0)
        elif x.dtype.kind not in "iufc" or not numerically_close(x, y, rule).all():
            raise Difference(f"{where}: numeric tolerance exceeded")
    if kind == "hvg":
        score = both / either if either else 1.0
        if score < rule["min_jaccard"]:
            raise Difference(f"{where}: HVG Jaccard {score} below threshold")
        return {"jaccard": score}
    if kind == "pca" and not (plus | minus).all():
        raise Difference(f"{where}: PCA components differ after sign alignment")
    return {"passed": True}


def slot_shape(node):
    if hasattr(node, "shape"):
        return tuple(node.shape)
    if node.attrs.get("encoding-type") in ("csr_matrix", "csc_matrix"):
        return tuple(node.attrs["shape"])
    if node.attrs.get("encoding-type") == "dataframe":
        return (slot_shape(node[node.attrs["_index"]])[0], len(node.attrs["column-order"]))
    for name in ("codes", "values"):
        if name in node:
            return tuple(node[name].shape)
    raise ValueError("cannot read AnnData axis shape")


def validate_axes(root):
    n, m = slot_shape(root["obs"])[0], slot_shape(root["var"])[0]
    def require_shape(node, expected, path):
        shape = slot_shape(node)
        if shape[:len(expected)] != expected:
            raise ValueError(f"invalid AnnData axes at {path}: {shape} vs {expected}")
    for name, size in (("obs",n), ("var",m)):
        for key in root[name]:
            require_shape(root[name][key], (size,), f"{name}/{key}")
    if "X" in root and root["X"].attrs.get("encoding-type") != "null":
        require_shape(root["X"], (n,m), "X")
    for mapping, axes in (("layers",(n,m)), ("obsm",(n,)), ("varm",(m,)), ("obsp",(n,n)), ("varp",(m,m))):
        if mapping in root:
            for name in root[mapping]:
                require_shape(root[mapping][name], axes, f"{mapping}/{name}")
    if "raw" in root and root["raw"].attrs.get("encoding-type") != "null":
        raw = root["raw"]
        rm = slot_shape(raw["var"])[0]
        if "X" in raw:
            require_shape(raw["X"], (n,rm), "raw/X")
    return n, m


def compare(expected, actual, mode="strict", config=None):
    try:
        import anndata as ad
        import h5py
        import numpy as np
    except ImportError as exc:
        raise ValueError(f"the AnnData gate requires anndata in this interpreter ({exc})") from exc
    if mode == "strict" and config is not None:
        raise ValueError("select semantic mode for explicit slot rules")
    rules = rules_for(config) if mode == "semantic" else {}
    results = {}
    def open_store(path, stack):
        if path.is_dir():
            import zarr
            args = {"use_consolidated": False} if int(zarr.__version__.split(".")[0]) >= 3 else {}
            return zarr.open_group(str(path), mode="r", **args)
        h = stack.enter_context(h5py.File(path, "r"))
        if "encoding-type" not in h.attrs:
            # Upgrade pre-encoding H5AD through AnnData's backed legacy decoder.
            legacy = ad.read_h5ad(path, backed="r")
            stack.callback(legacy.file.close)
            upgraded = Path(stack.enter_context(TemporaryDirectory()))/"legacy.h5ad"
            legacy.write_h5ad(upgraded)
            return stack.enter_context(h5py.File(upgraded, "r"))
        return h

    def visit(a, b, where):
        attrs = [{k: plain(v) for k,v in node.attrs.items() if k != "_ARRAY_DIMENSIONS"} for node in (a,b)]
        kinds = [meta.get("encoding-type", "") for meta in attrs]
        sparse = {"csr_matrix", "csc_matrix"}
        rule = rules.get(where)
        if kinds[0] in sparse or kinds[1] in sparse:
            if not set(kinds) <= sparse:
                raise Difference(f"{where}: sparse versus dense")
            if rule and rule["kind"] != "numeric":
                raise ValueError(f"{where}: sparse slot requires a numeric rule")
            if not typed_equal(*[{k: v for k, v in meta.items() if k != "encoding-type"} for meta in attrs]):
                raise Difference(f"{where}: sparse attributes differ")
            sparse_compare(a, b, where, rule or {})
            if rule:
                results[where] = {"passed": True}
            return
        known = {"anndata","raw","dict","dataframe","categorical","array","string-array","string",
                 "numeric-scalar","rec-array","nullable-integer","nullable-boolean","nullable-string-array",
                 "nullable-float","nullable-floating","null"}
        if any(k not in known for k in kinds):
            raise ValueError(f"cannot read AnnData {where}: unknown encoding {kinds}")
        if any(kind.startswith("nullable-") for kind in kinds):
            if not typed_equal(*attrs):
                raise Difference(f"{where}: nullable encoding differs")
            nullable_compare(a, b, where, rule)
            if rule:
                results[where] = {"passed": True}
            return
        if rule:
            if rule["kind"] != "clusters" and not typed_equal(*attrs):
                raise Difference(f"{where}: attributes differ")
            results[where] = semantic(a, b, rule, where)
            return
        if not typed_equal(*attrs):
            raise Difference(f"{where}: encoding or attributes differ")
        if hasattr(a, "shape") != hasattr(b, "shape"):
            raise Difference(f"{where}: array/group differs")
        if hasattr(a, "shape"):
            string = kinds[0] in ("string-array", "string")
            if a.shape != b.shape or not string and a.dtype != b.dtype:
                raise Difference(f"{where}: shape or dtype differs")
            for region in blocks(a.shape, a.dtype.itemsize):
                if not exact_array(a[region], b[region], string):
                    raise Difference(f"{where}: logical values differ within {region}")
        else:
            def keys(group):
                visible = set(group.keys())
                if where == "":
                    for name in ("raw", "X"):
                        if name in visible and group[name].attrs.get("encoding-type") == "null":
                            visible.remove(name)
                return visible
            left_keys, right_keys = keys(a), keys(b)
            if left_keys != right_keys:
                raise Difference(f"{where or 'root'}: keys differ {sorted(left_keys ^ right_keys)}")
            if kinds[0] == "dataframe" and where + "/" + attrs[0]["_index"] in rules:
                raise ValueError(f"{where}: axis identifiers must match exactly")
            for k in sorted(left_keys):
                visit(a[k], b[k], where + "/" + k if where else k)

    with ExitStack() as stack:
        left, right = (open_store(p, stack) for p in (expected, actual))
        if left.attrs.get("encoding-type") != "anndata" or right.attrs.get("encoding-type") != "anndata":
            raise ValueError("cannot read AnnData root encoding")
        if any(k not in node for k in ("obs", "var") for node in (left, right)):
            raise ValueError("cannot read AnnData axes")
        visit(left, right, "")
        if rules.keys() != results.keys():
            raise ValueError(f"unmatched semantic slots: {sorted(rules.keys()-results.keys())}")
        n, m = validate_axes(left)
        validate_axes(right)
        result = {"observations": n, "variables": m}
    if rules:
        result.update(mode="semantic", slots=results, rules=rules,
                      config_sha256=hashlib.sha256(config.read_bytes()).hexdigest())
    return result
