"""Publish a completed set of workflow artifacts atomically."""

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


def checksum(path, algorithm="sha256"):
    h = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def file_stamp(path):
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def source_identity(path, locked=None):
    stamp = file_stamp(path)
    # POSIX ctime changes on data edits even if mtime is restored. A staged copy or
    # a platform without a reliable change time takes the full checksum path.
    if (
        locked
        and os.name == "posix"
        and stamp[1]
        and locked["stamp"] == stamp
        and locked["path"] == str(path.resolve())
    ):
        return locked
    digest = checksum(path)
    if file_stamp(path) != stamp or locked and digest != locked["sha256"]:
        raise ValueError(f"source VCF differs from the scatter input: {path}")
    return {"path": str(path.resolve()), "stamp": stamp, "sha256": digest}


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


@contextmanager
def new_directory(path):
    path = Path(path).absolute()
    if path.exists() or path.is_symlink():
        raise ValueError(f"choose a new output directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".bioopt-", dir=path.parent) as work:
        staged = Path(work) / "result"
        staged.mkdir()
        yield staged
        staged.rename(path)
