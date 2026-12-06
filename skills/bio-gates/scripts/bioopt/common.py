from contextlib import contextmanager
import hashlib
import os
import gzip

GZIP_SUFFIXES = (".gz", ".bgz", ".bgzf")


EDGE_CASES = ("variants", "population", "clustering", "spatial", "response")


class Difference(Exception):
    """Two readable inputs differ under the selected comparison."""


def open_text(path):
    opener = gzip.open if path.suffix.lower() in GZIP_SUFFIXES else open
    return opener(path, "rt", encoding="utf-8-sig", newline="")


@contextmanager
def fingerprinted(path):
    """Attribute the bytes actually scored, and fail if the open input changes."""
    with path.open("rb") as stream:
        def stamp():
            st = os.fstat(stream.fileno())
            return st.st_size, st.st_mtime_ns, st.st_ctime_ns
        before = stamp()
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        stream.seek(0)
        yield stream, digest.hexdigest()
        if stamp() != before:
            raise ValueError(f"input changed during scoring: {path}")
