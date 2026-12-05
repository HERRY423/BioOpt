import numpy as np
import pyarrow.parquet as pq


def aggregate(path):
    table = pq.ParquetFile(path).read(use_threads=False)
    spots = table["spot"].to_numpy()
    return np.bincount(spots, weights=table["signal"].to_numpy()) / np.bincount(spots)
