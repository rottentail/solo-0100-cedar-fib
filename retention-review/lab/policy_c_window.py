"""Policy C contrast: time/generation-window WAL retention WITHOUT a receipt
projection. Shows why a window-only policy fails the publisher's requirement
to query submissions that were checkpointed/reclaimed long ago and loses
cross-boundary same-id/different-content protection.

Runs only a small reference scan on a copy of the fault scenario; writes
evidence/policy-c-window.json. Does not touch the application.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from cedarlab import COPY_ROOT, LAB_ROOT, frame_spans, write_json
from cedarfib.encoding import decode
from cedarfib.frames import checksum as cf_checksum
from cedarfib.release import parse_release

SCENARIO = LAB_ROOT / "scenario"


def window_scan(volume: Path, keep_last: int):
    data = (volume / "cedar.wal").read_bytes()
    spans = list(frame_spans(data))
    complete = []
    for offset, end, magic, size, rev, crc in spans:
        if end > len(data):
            break
        body = data[offset + 20:end]
        if cf_checksum(rev, body) != crc:
            raise RuntimeError(f"crc fail rev {rev}")
        complete.append((rev, body))
    total = len(complete)
    kept = complete[-keep_last:] if keep_last < total else complete
    receipts = {}
    for rev, body in kept:
        release = parse_release(decode(body))
        receipts[release.request] = {"revision": rev, "digest": release.digest,
                                     "count": len(release.changes)}
    return {"total_frames": total, "keep_last": keep_last, "kept_frames": len(kept),
            "kept_revision_range": [kept[0][0], kept[-1][0]] if kept else None,
            "receipts": receipts}


def main():
    results = []
    for keep in (10, 30):
        dst = COPY_ROOT / f"policy-c-window-{keep}"
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(SCENARIO, dst)
        scan = window_scan(dst, keep)
        special = json.loads((Path(__file__).resolve().parents[1] / "evidence" /
                              "fault-scenario-meta.json").read_text(encoding="utf-8"))["special"]
        reach = {}
        for key in ("early", "boundary31", "covered61", "fm-suffix-a", "fm-suffix-b"):
            rid = special[key]["request"]
            rec = scan["receipts"].get(rid)
            reach[key] = {"request": rid, "expected_revision": special[key]["revision"],
                          "reachable_in_window": rec is not None,
                          "window_revision": rec["revision"] if rec else None}
        # Collision semantics under C for the reclaimed early request id:
        # the receipt map no longer contains fm-early-0001, so the receipt
        # layer cannot enforce request-reused; only the base-generation fence
        # remains (and a re-based same-id/different-content publish would be
        # accepted as a new generation).
        early_id = special["early"]["request"]
        collision_enforceable = early_id in scan["receipts"]
        results.append({"keep_last_frames": keep, "scan": {k: v for k, v in scan.items()
                                                           if k != "receipts"},
                        "special_reachability": reach,
                        "cross_boundary_collision_protection": collision_enforceable})
        shutil.rmtree(dst, ignore_errors=True)
    out = {"policy": "C-window-only-no-receipt-index", "results": results,
           "conclusion": "窗口外的历史回执不可达，且跨回收边界的同标识异内容冲突失去回执层拦截。"}
    write_json("policy-c-window.json", out)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
