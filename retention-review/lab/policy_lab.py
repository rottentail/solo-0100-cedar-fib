"""Reference model for retention Policy B (checkpoint-anchored WAL reclaim +
a checksummed durable receipt index).

This is DECISION-SUPPORT instrumentation, not an application change:
  * Policy A is the shipped behavior, exercised through the real
    cedarfib.replay.recover / Volume code paths.
  * Policy B is evaluated here as a small reference recovery model that reuses
    cedarfib's manifest verification and frame checksum rules. It operates on
    copies of real volumes (or fixtures built with the same frame format).

Policy B layout after a reclaim at manifest boundary T:
  cedar.manifest            unchanged (through = T, segments cover <= T)
  cedar.receipts            checksummed frames CRR1, one receipt per request
                            (request, revision, digest, count) — the projection
                            of every confirmed submission, including frames
                            reclaimed from the WAL
  cedar.wal                 rotated atomically: one anchor frame CFA1 carrying
                            revision T, followed by CFW1 frames for revisions
                            T+1.. (empty immediately after a full reclaim)

Crash-before-reclaim state (full CFW1 chain from revision 1 plus a receipt
index) is accepted in legacy/merge mode.
"""
from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from cedarfib.encoding import decode, encode
from cedarfib.errors import DamagedVolume
from cedarfib.frames import HEADER as CF_HEADER, MAGIC as CF_MAGIC, checksum as cf_checksum, walk as cf_walk
from cedarfib.journal import Journal
from cedarfib.manifest import load as load_manifest
from cedarfib.receipts import Receipt
from cedarfib.replay import recover as p1_recover
from cedarfib.release import parse_release
from cedarfib.rules import Version

R_MAGIC = b"CRR1"  # receipt-index frame
A_MAGIC = b"CFA1"  # WAL anchor frame
R_HEADER = struct.Struct(">4sIQI")


class PolicyFault(RuntimeError):
    """Reference-model detection of an unverifiable policy-B volume."""


def r_checksum(seq: int, body: bytes) -> int:
    return zlib.crc32(body, zlib.crc32(struct.pack(">Q", seq)))


def r_pack(seq: int, record: dict) -> bytes:
    body = encode(record)
    return R_HEADER.pack(R_MAGIC, len(body), seq, r_checksum(seq, body)) + body


def r_walk(data: bytes):
    """Yield (seq, record_dict, end); strict like cedarfib.frames.walk."""
    offset = 0
    expected = 1
    consumed = 0
    while len(data) - offset >= R_HEADER.size:
        magic, size, seq, crc = R_HEADER.unpack_from(data, offset)
        if magic != R_MAGIC or not 1 <= size <= 4 * 1024 * 1024 or seq != expected:
            raise PolicyFault(f"invalid receipt-index header at byte {offset}")
        end = offset + R_HEADER.size + size
        if end > len(data):
            return  # incomplete tail: not a committed record
        body = data[offset + R_HEADER.size:end]
        if r_checksum(seq, body) != crc:
            raise PolicyFault(f"invalid receipt-index checksum at seq {seq}")
        yield seq, decode(body), end
        expected += 1
        offset = end
        consumed = end


def a_pack(anchor_through: int) -> bytes:
    body = b""
    return CF_HEADER.pack(A_MAGIC, 0, anchor_through, cf_checksum(anchor_through, body))


def write_receipt_index(path: Path, receipts: dict[str, Receipt]) -> int:
    blob = b"".join(
        r_pack(seq, {"request": r.request, "revision": r.revision,
                     "digest": r.digest, "count": r.count})
        for seq, r in enumerate(receipts.values(), start=1)
    )
    path.write_bytes(blob)
    return len(blob)


def read_receipt_index(path: Path) -> tuple[dict[str, Receipt], int]:
    if not path.exists():
        return {}, 0
    data = path.read_bytes()
    receipts: dict[str, Receipt] = {}
    consumed = 0
    for _seq, record, end in r_walk(data):
        consumed = end
        receipt = Receipt(**{k: record[k] for k in ("revision", "request", "digest", "count")})
        if receipt.request in receipts and receipts[receipt.request] != receipt:
            raise PolicyFault(f"divergent receipt index for {receipt.request}")
        receipts[receipt.request] = receipt
    return receipts, len(data) - consumed


def p1_recovery_snapshot(volume: Path):
    """Run the shipped P1 recovery on a volume (caller must own no server)."""
    manifest = load_manifest(volume)
    restarted = p1_recover(volume, manifest, Journal(volume))
    return manifest, restarted


def materialize_policy_b(src: Path, dst: Path, *, keep_full_wal_as_legacy: bool = False) -> dict:
    """Create a Policy-B layout copy of a P1 volume at its manifest boundary."""
    import shutil
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)

    manifest, restarted = p1_recovery_snapshot(dst)
    receipts = restarted.receipts
    t = manifest.through
    wal_path = dst / "cedar.wal"
    wal_before = wal_path.stat().st_size if wal_path.exists() else 0
    data = wal_path.read_bytes() if wal_path.exists() else b""

    # Locate the frame whose revision equals the installed boundary T.
    cut = None
    first_suffix_rev = None
    offset = 0
    while len(data) - offset >= CF_HEADER.size:
        magic, size, revision, crc = CF_HEADER.unpack_from(data, offset)
        end = offset + CF_HEADER.size + size
        if end > len(data):
            break
        if magic == CF_MAGIC and revision == t:
            cut = end
        if magic == CF_MAGIC and revision > t and first_suffix_rev is None:
            first_suffix_rev = revision
        offset = end

    receipt_bytes = write_receipt_index(dst / "cedar.receipts", receipts)

    if keep_full_wal_as_legacy:
        wal_after = wal_before  # crash state: index durable, reclaim not started
        mode = "legacy-full-wal+index"
    else:
        if cut is None:
            # No frame at exactly the boundary (e.g. boundary came from a
            # manifest installed by a crashed-away maintenance path); keep the
            # full chain rather than invent an anchor.
            wal_after = wal_before
            mode = "legacy-full-wal"
        else:
            suffix = data[cut:]
            wal_path.write_bytes(a_pack(t) + suffix)
            wal_after = wal_path.stat().st_size
            mode = "anchored"
    return {
        "dst": str(dst), "anchor_through": t, "receipts": len(receipts),
        "receipt_index_bytes": receipt_bytes,
        "wal_before_bytes": wal_before, "wal_after_bytes": wal_after,
        "suffix_first_revision": first_suffix_rev, "mode": mode,
    }


@dataclass
class BRecovery:
    mode: str
    revision: int
    manifest_through: int
    active: dict
    receipts: dict
    state_frames: int
    replayed: int
    receipt_index_frames: int
    tail_dropped_bytes: int


def _walk_state_frames(data: bytes):
    """Walk either anchored (CFA1 then CFW1 from T+1) or legacy (CFW1 from 1)."""
    if not data:
        return "empty", 0, iter(()), 0
    magic0, _size0, rev0, _crc0 = CF_HEADER.unpack_from(data, 0)
    if magic0 == A_MAGIC:
        anchor_t = rev0
        rest = data[CF_HEADER.size:]
        return "anchored", anchor_t, _anchored_walk(rest, anchor_t + 1), CF_HEADER.size
    if magic0 == CF_MAGIC:
        return "legacy", 0, cf_walk(data), 0
    raise PolicyFault("unknown WAL magic")


def _anchored_walk(data: bytes, expected_first: int):
    from cedarfib.frames import checksum
    offset = 0
    expected = expected_first
    consumed = 0
    while len(data) - offset >= CF_HEADER.size:
        magic, size, revision, crc = CF_HEADER.unpack_from(data, offset)
        if magic != CF_MAGIC or not 1 <= size <= 1024 * 1024 or revision != expected:
            raise PolicyFault(f"invalid anchored WAL header at byte {offset}")
        end = offset + CF_HEADER.size + size
        if end > len(data):
            return
        body = data[offset + CF_HEADER.size:end]
        if checksum(revision, body) != crc:
            raise PolicyFault(f"invalid WAL checksum at revision {revision}")
        yield revision, body, end
        expected += 1
        offset = end
        consumed = end


def recover_b(root: Path) -> BRecovery:
    root = Path(root)
    manifest = load_manifest(root)

    index_receipts, index_tail = read_receipt_index(root / "cedar.receipts")
    index_frames = len(index_receipts)

    wal_data = (root / "cedar.wal").read_bytes() if (root / "cedar.wal").exists() else b""
    mode, anchor, frame_iter, header_skip = _walk_state_frames(wal_data)

    active: dict = {}
    receipts = dict(index_receipts)
    revision = manifest.through
    state_frames = 0
    max_end = header_skip
    for through, body, end in frame_iter:
        state_frames += 1
        max_end = header_skip + end if mode == "anchored" else end
        try:
            release = parse_release(decode(body))
            if release.base != through - 1 or release.request in receipts and receipts[release.request].digest != release.digest:
                # Note: a same-request retry never appends a frame, so a
                # duplicate request here with equal digest would be anomalous;
                # a divergent digest is the collision/ corruption case.
                raise ValueError("release chain/receipt conflict")
        except (ValueError, DamagedVolume) as exc:
            raise PolicyFault(f"invalid release at revision {through}: {exc}") from exc
        if release.request not in receipts:
            receipts[release.request] = Receipt(through, release.request, release.digest, len(release.changes))
        revision = through
        if through > manifest.through:
            for edit in release.changes:
                active[edit.prefix] = Version(through, edit.outlet)
    wal_tail = len(wal_data) - max_end if wal_data else 0
    return BRecovery(mode=mode, revision=revision, manifest_through=manifest.through,
                     active=active, receipts=receipts, state_frames=state_frames,
                     replayed=max(0, revision - manifest.through),
                     receipt_index_frames=index_frames, tail_dropped_bytes=wal_tail + index_tail)


def digest_of_body(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()
