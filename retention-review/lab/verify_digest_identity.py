"""Verify the recovery cost observation: a receipt's digest is exactly the
SHA-256 of its canonical frame body (the bytes Journal.append writes are
encode(release.wire()), and Receipt.digest is fingerprint(encode(wire))).

Checks every frame of the two comparison volumes (and any other lab volumes
present) and writes evidence/digest-identity.json. Read-only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from cedarlab import LAB_ROOT, VOL_ROOT, frame_spans, write_json
from cedarfib.manifest import load as load_manifest
from cedarfib.journal import Journal
from cedarfib.replay import recover


def check_volume(volume: Path) -> dict:
    wal = volume / "cedar.wal"
    if not wal.exists():
        return {"volume": str(volume), "skipped": True}
    manifest = load_manifest(volume)
    restarted = recover(volume, manifest, Journal(volume))
    receipts_by_rev = {r.revision: r for r in restarted.receipts.values()}
    data = wal.read_bytes()
    checked = mismatches = 0
    bad = []
    for offset, end, _magic, size, rev, _crc in frame_spans(data):
        if end > len(data):
            break
        body = data[offset + 20:end]
        digest = hashlib.sha256(body).hexdigest()
        receipt = receipts_by_rev.get(rev)
        checked += 1
        if receipt is None or receipt.digest != digest:
            mismatches += 1
            if len(bad) < 5:
                bad.append({"revision": rev, "receipt": receipt.digest if receipt else None,
                            "body_sha256": digest})
    return {"volume": str(volume), "frames_checked": checked, "mismatches": mismatches,
            "all_equal": mismatches == 0 and checked > 0, "examples": bad}


def main():
    targets = [VOL_ROOT / "short", VOL_ROOT / "long",
               LAB_ROOT / "scenario", LAB_ROOT / "witness-lab" / "witness"]
    results = [check_volume(p) for p in targets if p.exists()]
    out = {"claim": "Receipt.digest == sha256(canonical frame body) for every frame",
           "results": results,
           "all_volumes_equal": all(r.get("all_equal", False) for r in results)}
    write_json("digest-identity.json", out)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not out["all_volumes_equal"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
