"""Atomic local artifacts and content hashes for frozen benchmark inputs."""

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(9):
            try:
                temp.replace(path)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 8:
                    raise
                time.sleep(min(0.01 * 2**attempt, 0.25))
    finally:
        temp.unlink(missing_ok=True)


def stream_hash(stream):
    value = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        value.update(chunk)
    return value.hexdigest()


def load_digest_cache(path):
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(entries, dict):
        return {}
    return {k: v for k, v in entries.items() if isinstance(v, list) and len(v) == 2
            and isinstance(v[1], str) and len(v[1]) == 64 and all(c in "0123456789abcdef" for c in v[1])}


def change_stamp(stream):
    st = os.fstat(stream.fileno())
    changed = st.st_ctime_ns
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        class Basic(ctypes.Structure):
            _fields_ = [("times", ctypes.c_longlong * 4), ("attributes", wintypes.DWORD)]
        info = Basic()
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        if not ctypes.windll.kernel32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        changed = info.times[3]  # NTFS change time, independent of writable last-write time.
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, changed] if st.st_ino and changed else None


def digest(path, cache=None):
    if path.is_dir():
        result = hashlib.sha256()
        def walk(directory):
            for entry in sorted(directory.iterdir(), key=lambda p: p.name):
                if entry.is_symlink():
                    raise ValueError(f"Cannot freeze a symbolic link within an input directory: {entry}")
                name = entry.relative_to(path).as_posix().encode()
                result.update(len(name).to_bytes(8, "big") + name)
                if entry.is_dir():
                    result.update(b"D")
                    walk(entry)
                elif entry.is_file():
                    result.update(b"F" + bytes.fromhex(digest(entry, cache)))
                else:
                    raise ValueError(f"Unsupported input directory entry: {entry}")
        walk(path)
        return "tree-sha256:" + result.hexdigest()
    with path.open("rb") as stream:
        if cache is None:
            return stream_hash(stream)
        stamp = change_stamp(stream)
        # On Windows even NTFS ChangeTime can repeat across two completed writes.
        # Keep the before/after check, but read the bytes on each verification.
        cacheable = os.name != "nt" and stamp is not None
        key = str(path)
        entry = cache.get(key) if cacheable else None
        if entry and entry[0] == stamp:
            return entry[1]
        value = stream_hash(stream)
        if change_stamp(stream) != stamp:
            raise ValueError(f"Frozen input changed while hashing: {path}")
        if cacheable:
            cache[key] = [stamp, value]
        else:
            cache.pop(key, None)
        return value
