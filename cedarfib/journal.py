import os

from .disk import bounded_read, sync_dir
from .encoding import encode
from .errors import Fault
from .frames import pack
from .limits import WAL_BYTES


class Journal:
    def __init__(self, root):
        self.path = root / "cedar.wal"

    def read(self):
        return bounded_read(self.path, WAL_BYTES) if self.path.exists() else b""

    def append(self, revision, release):
        frame = pack(revision, encode(release.wire()))
        size = self.path.stat().st_size if self.path.exists() else 0
        if size + len(frame) > WAL_BYTES:
            raise Fault(507, "journal-full", "卷已到日志保留上限，不能确认新的发布。")
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            pending = memoryview(frame)
            while pending:
                written = os.write(fd, pending)
                if written <= 0:
                    raise OSError("short journal write")
                pending = pending[written:]
            os.fsync(fd)
            if size == 0:
                sync_dir(self.path.parent)
        finally:
            os.close(fd)

    def trim_tail(self, size):
        with self.path.open("r+b") as stream:
            stream.truncate(size)
            os.fsync(stream.fileno())
