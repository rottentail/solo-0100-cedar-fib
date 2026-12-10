from dataclasses import dataclass
import re
import uuid

from .disk import atomic_file, bounded_read
from .encoding import decode, encode, fingerprint
from .errors import DamagedVolume

HEX = re.compile(r"[a-f0-9]{64}\Z")
ID = re.compile(r"[a-f0-9]{32}\Z")


@dataclass(frozen=True)
class Descriptor:
    name: str
    digest: str
    through: int


@dataclass(frozen=True)
class Manifest:
    identity: str
    generation: int = 0
    through: int = 0
    runs: tuple[Descriptor, ...] = ()

    def install(self, root, through, runs):
        next_manifest = Manifest(self.identity, self.generation + 1, through, tuple(runs))
        save(root, next_manifest)
        return next_manifest


def save(root, manifest):
    document = {"format": "cedar-manifest-1", "identity": manifest.identity,
                "generation": manifest.generation, "through": manifest.through,
                "runs": [vars(ref) for ref in manifest.runs]}
    payload = encode(document)
    atomic_file(root / "cedar.manifest", fingerprint(payload).encode() + b"\n" + payload)


def load(root):
    path = root / "cedar.manifest"
    if not path.exists():
        if (root / "cedar.wal").exists() or any(root.glob("layer-*.run")):
            raise DamagedVolume("manifest missing from used volume")
        manifest = Manifest(uuid.uuid4().hex)
        save(root, manifest)
        return manifest
    try:
        digest, payload = bounded_read(path, 1024 * 1024).split(b"\n", 1)
        doc = decode(payload)
        if digest != fingerprint(payload).encode() or doc["format"] != "cedar-manifest-1":
            raise ValueError("manifest fingerprint or version")
        identity, generation, through = doc["identity"], doc["generation"], doc["through"]
        if not ID.fullmatch(identity) or type(generation) is not int or generation < 0 or type(through) is not int or through < 0:
            raise ValueError("manifest identity or counters")
        refs = tuple(Descriptor(**item) for item in doc["runs"])
        marks = [ref.through for ref in refs]
        if any(type(mark) is not int or mark <= 0 for mark in marks) or marks != sorted(set(marks)) or (marks[-1] if marks else 0) != through:
            raise ValueError("segment boundaries")
        if any(not re.fullmatch(r"layer-[a-f0-9]{32}\.run", ref.name) or not HEX.fullmatch(ref.digest) for ref in refs) or len({ref.name for ref in refs}) != len(refs):
            raise ValueError("invalid segment descriptor")
        return Manifest(identity, generation, through, refs)
    except (KeyError, TypeError, ValueError, OSError, RecursionError) as exc:
        raise DamagedVolume("manifest could not be verified") from exc
