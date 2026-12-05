import numpy as np
import pyarrow.parquet as pq


def aggregate(path):
    sums = np.zeros(1024)
    counts = np.zeros(1024, dtype=np.int64)
    with pq.ParquetFile(path) as source:
        for batch in source.iter_batches(columns=["spot", "signal"], batch_size=8192, use_threads=False):
            spots = batch.column(0).to_numpy()
            sums += np.bincount(spots, weights=batch.column(1).to_numpy(), minlength=len(sums))
            counts += np.bincount(spots, minlength=len(sums))
    return sums / counts
