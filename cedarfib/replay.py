from dataclasses import dataclass

from .encoding import decode
from .errors import DamagedVolume, Fault
from .frames import walk
from .receipts import issued
from .release import parse_release
from .rules import Version
from . import segments


@dataclass(frozen=True)
class Restart:
    revision: int
    active: dict
    receipts: dict
    layers: tuple
    recovered: int
    discarded: int


def recover(root, manifest, journal):
    layers, floor = [], 0
    for ref in manifest.runs:
        layers.append(segments.load(root, ref, floor))
        floor = ref.through
    data = journal.read()
    through, consumed = 0, 0
    active, receipts = {}, {}
    for through, body, consumed in walk(data):
        try:
            release = parse_release(decode(body))
            if release.base != through - 1 or release.request in receipts:
                raise ValueError("release chain")
        except (ValueError, Fault, RecursionError) as exc:
            raise DamagedVolume(f"invalid release at revision {through}") from exc
        receipts[release.request] = issued(through, release)
        if through > manifest.through:
            for edit in release.changes:
                active[edit.prefix] = Version(through, edit.outlet)
    if through < manifest.through:
        raise DamagedVolume("journal ended before installed boundary")
    dropped = len(data) - consumed
    if dropped:
        journal.trim_tail(consumed)
    return Restart(through, active, receipts, tuple(layers), through - manifest.through, dropped)
