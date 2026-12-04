"""Acquire only named fixtures and verify the registered bytes on every use."""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen
from http.client import HTTPException

from .common import Difference

DATA = Path(__file__).resolve().parent / "data"


def catalog():
    return json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))


def entry_for(identifier):
    try:
        return catalog()[identifier]
    except KeyError:
        raise ValueError(f"unknown fixture {identifier!r}, see 'bioopt fixture list'") from None


def verify_stream(stream, entry, writer=None):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
        if writer is not None:
            writer.write(chunk)
    actual = digest.hexdigest()
    if actual != entry["sha256"]:
        raise Difference(f"{entry['filename']}: expected SHA-256 {entry['sha256']}, found {actual}")


def verified(identifier, path):
    entry = entry_for(identifier)
    with path.open("rb") as stream:
        verify_stream(stream, entry)
    return {"id": identifier, "path": str(path.resolve()), "sha256": entry["sha256"]}


def fetch(identifier, directory, source=None):
    entry = entry_for(identifier)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / entry["filename"]
    if destination.exists():
        return verified(identifier, destination)
    if source is None and entry.get("bundled"):
        source = DATA / entry["filename"]
    origins = [source] if source is not None else entry["urls"]
    errors = []
    for origin in origins:
        temporary = None
        try:
            if source is not None:
                reader = source.open("rb")
            else:
                reader = urlopen(Request(origin, headers={"User-Agent": "BioOpt fixture downloader"}), timeout=30)
            with reader, NamedTemporaryFile(dir=directory, prefix=".bioopt-", delete=False) as writer:
                temporary = Path(writer.name)
                verify_stream(reader, entry, writer)
            temporary.replace(destination)
            return {"id": identifier, "path": str(destination.resolve()), "sha256": entry["sha256"],
                    "source": str(origin)}
        except (OSError, HTTPException, Difference) as exc:
            if source is not None:
                raise
            errors.append(f"{origin}: {exc}")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    raise ValueError("fixture download failed: " + " | ".join(errors))
