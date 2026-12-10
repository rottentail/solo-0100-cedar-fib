from dataclasses import dataclass
from types import MappingProxyType
import uuid

from .disk import atomic_file, bounded_read
from .encoding import decode, encode, fingerprint
from .errors import DamagedVolume, Fault
from .limits import SEGMENT_BYTES
from .manifest import Descriptor
from .rules import Version, read_edit


@dataclass(frozen=True)
class Segment:
    ref: Descriptor
    entries: MappingProxyType
    size: int


def write(root, versions, through):
    rows = [[prefix.text, version.outlet, version.revision]
            for prefix, version in sorted(versions.items())]
    payload = encode({"format": "cedar-layer-1", "through": through, "rows": rows})
    if len(payload) > SEGMENT_BYTES:
        raise Fault(507, "layer-full", "有序段超过卷的单段大小上限。")
    ref = Descriptor(f"layer-{uuid.uuid4().hex}.run", fingerprint(payload), through)
    atomic_file(root / ref.name, payload)
    return Segment(ref, MappingProxyType(dict(versions)), len(payload))


def load(root, ref, after):
    try:
        data = bounded_read(root / ref.name, SEGMENT_BYTES)
        if fingerprint(data) != ref.digest:
            raise ValueError("layer fingerprint")
        doc = decode(data)
        if doc["format"] != "cedar-layer-1" or doc["through"] != ref.through:
            raise ValueError("layer format or boundary")
        rows = {}
        previous = None
        for prefix, outlet, revision in doc["rows"]:
            edit = read_edit({"prefix": prefix, "outlet": outlet})
            if previous is not None and edit.prefix <= previous:
                raise ValueError("layer ordering")
            if type(revision) is not int or not after < revision <= ref.through:
                raise ValueError("layer revision")
            rows[edit.prefix] = Version(revision, edit.outlet)
            previous = edit.prefix
        return Segment(ref, MappingProxyType(rows), len(data))
    except (Fault, KeyError, TypeError, ValueError, OSError, RecursionError) as exc:
        raise DamagedVolume(f"layer could not be verified: {ref.name}") from exc
