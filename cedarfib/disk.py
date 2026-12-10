import os
from pathlib import Path
import tempfile


def sync_dir(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_root(root):
    root = Path(root).resolve()
    if not root.exists():
        root.mkdir()
        sync_dir(root.parent)
    return root


def atomic_file(destination, data):
    fd, name = tempfile.mkstemp(prefix=".cedar-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, destination)
        sync_dir(destination.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def bounded_read(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"file exceeds budget: {path.name}")
    return data
