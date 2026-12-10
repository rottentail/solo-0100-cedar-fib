import struct
import zlib

from .errors import DamagedVolume
from .limits import FRAME_BYTES

HEADER = struct.Struct(">4sIQI")
MAGIC = b"CFW1"


def checksum(revision, body):
    return zlib.crc32(body, zlib.crc32(struct.pack(">Q", revision)))


def pack(revision, body):
    return HEADER.pack(MAGIC, len(body), revision, checksum(revision, body)) + body


def walk(data):
    """Yield complete frames. An incomplete final header/body is not a commit."""
    offset = 0
    expected = 1
    while len(data) - offset >= HEADER.size:
        magic, size, revision, crc = HEADER.unpack_from(data, offset)
        if magic != MAGIC or not 1 <= size <= FRAME_BYTES or revision != expected:
            raise DamagedVolume(f"invalid journal header at byte {offset}")
        end = offset + HEADER.size + size
        if end > len(data):
            return
        body = data[offset + HEADER.size:end]
        if checksum(revision, body) != crc:
            raise DamagedVolume(f"invalid journal checksum at revision {revision}")
        yield revision, body, end
        expected += 1
        offset = end
