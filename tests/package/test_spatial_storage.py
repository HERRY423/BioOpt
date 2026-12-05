import json

import pytest

pa = pytest.importorskip("pyarrow")
np = pytest.importorskip("numpy")
import pyarrow.parquet as pq
from bioopt import columnar, spatial_store
from bioopt.cli import main
from bioopt.common import Difference


@pytest.mark.parametrize("kind", ["parquet", "arrow", "spatialdata"])
def test_storage_controls(kind, capsys):
    if kind == "spatialdata":
        pytest.importorskip("zarr")
    assert main(["prove", kind]) == 0
    assert json.loads(capsys.readouterr().out)["detected"]


def test_cross_format_misaligned_batches_and_last_value(tmp_path):
    ref, stream = tmp_path/"ref.parquet", tmp_path/"out.ipc"
    n = 16435
    t = pa.table({"id": np.arange(n), "nested": pa.array([[float("nan"), None]] * n)})
    pq.write_table(t, ref, row_group_size=2391, use_compliant_nested_type=False)
    def write(data):
        with pa.ipc.new_file(str(stream), data.schema) as writer:
            writer.write_table(data, max_chunksize=1427)
    write(t)
    assert columnar.compare(ref, stream)["rows"] == n
    for changed in (t.slice(1), t.replace_schema_metadata({"unit": "counts"}), t.slice(0, n-1),
                    pa.concat_tables([t.slice(0, n-1), t.slice(0, 1)])):
        write(changed)
        with pytest.raises(Difference):
            columnar.compare(ref, stream)


def test_partition_boundaries_order_and_empty_tables(tmp_path):
    folder = tmp_path/"points.parquet"
    folder.mkdir()
    items = pa.table({"id": [2, 10]})
    for n, p in enumerate([2, 10]):
        pq.write_table(items.slice(n, 1), folder/f"part.{p}.parquet")
    other = tmp_path/"actual.parquet"
    pq.write_table(items, other)
    assert columnar.compare(folder, other)["rows"] == 2
    pq.write_table(items.slice(0, 0), other)
    assert columnar.compare(other, other)["rows"] == 0
    with pytest.raises(Difference):
        columnar.compare(folder, other)


def test_arrow_preserves_nanosecond_times_and_ordered_categories(tmp_path):
    left, right = tmp_path/"left.ipc", tmp_path/"right.ipc"
    def write(path, tick, categories):
        table = pa.table({
            "time": pa.array([[tick]], type=pa.list_(pa.time64("ns"))),
            "rank": pa.DictionaryArray.from_arrays([1], pa.array(categories), ordered=True),
        })
        with pa.ipc.new_file(str(path), table.schema) as writer:
            writer.write_table(table)
    write(left, 1, [0., float("nan")])
    write(right, 1, [0., float("nan")])
    assert columnar.compare(left, right)["rows"] == 1
    write(right, 2, [0., float("nan")])
    with pytest.raises(Difference, match="time"):
        columnar.compare(left, right)
    write(right, 1, [3., float("nan")])
    with pytest.raises(Difference, match="ordered dictionary"):
        columnar.compare(left, right)


def test_rechunked_multidimensional_arrays_and_attributes(tmp_path):
    zarr = pytest.importorskip("zarr")
    paths = [tmp_path/"a.zarr", tmp_path/"b.zarr"]
    a = np.zeros((7, 17, 41), dtype="float32")
    for path, chunks in zip(paths, [(2, 3, 5), (4, 5, 7)]):
        root = zarr.open_group(str(path), mode="w")
        group = root.create_group("images").create_group("rna")
        if hasattr(group, "create_array"):
            group.create_array("0", data=a, chunks=chunks)
        else:
            group.create_dataset("0", data=a, chunks=chunks)
    assert spatial_store.compare(*paths)["elements"] == a.size
    arr = zarr.open_group(str(paths[1]), mode="a")["images/rna/0"]
    arr[-1, -1, -1] = -0.0
    with pytest.raises(Difference, match="values differ"):
        spatial_store.compare(*paths)
    arr[-1, -1, -1] = 0.0
    arr.attrs["coordinateTransformations"] = [{"type":"translation","translation":[1,0,0]}]
    with pytest.raises(Difference, match="transformations"):
        spatial_store.compare(*paths)
    (paths[0]/"points_data.bin").write_bytes(b"unrecognized")
    with pytest.raises(ValueError, match="unrecognized"):
        spatial_store.compare(*paths)
