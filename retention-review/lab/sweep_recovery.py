"""History-length scaling sweep against the 500 ms local recovery target.

For each target WAL size we build a valid post-checkpoint volume with the SAME
covering workload density (14 canonical prefixes per frame) using cedarfib's
real frame/segment/manifest writers. Each point is measured under:
  P1 = shipped full-WAL retention: real cedarfib.Volume constructor (which runs
       the real recover() from revision 1) + real subprocess spawn->ready;
  P2 = reference anchored-retention model: policy_lab.recover_b over a materialized
       receipt-index + anchor-WAL layout.

P2 is a model of the proposed policy, not a shipped code path; correctness of
the model is checked by comparing its receipt map against P1 recovery.
"""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path

from cedarlab import (
    COVER_CHANGES, COVER_ROUTES, SWEEP_ROOT, ServerProcess, cold_evict, stats, write_json,
)
from cedarfib.encoding import encode
from cedarfib.frames import pack
from cedarfib.manifest import Manifest, save as save_manifest
from cedarfib.prefix import parse_prefix
from cedarfib.rules import Version
from cedarfib.volume import Volume
import policy_lab

TARGETS_KIB = [48, 1024, 2048, 3072, 4096, 8192, 16384, 30720]
INPROC_REPS = 7
SUBPROC_REPS = 2


def sorted_changes():
    return sorted(COVER_CHANGES, key=lambda item: parse_prefix(item["prefix"]))


SORTED_CHANGES = sorted_changes()
VERSIONS = {parse_prefix(prefix): Version(0, outlet) for prefix, outlet in COVER_ROUTES}


def frame_for(label: str, i: int) -> bytes:
    request = f"sw{label}-{i:07d}"
    wire = {"base": i - 1, "request": request, "changes": SORTED_CHANGES}
    return pack(i, encode(wire))


def build_p1_fixture(label: str, target_kib: int) -> tuple[Path, int, int]:
    root = SWEEP_ROOT / f"p1-{label}"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)

    probe_frame = frame_for(label, 1)
    frame_len = len(probe_frame)
    n = max(1, target_kib * 1024 // frame_len)

    wal = root / "cedar.wal"
    with open(wal, "wb") as fh:
        for i in range(1, n + 1):
            fh.write(frame_for(label, i))
        fh.flush()
        os.fsync(fh.fileno())

    # Final covered state: every cover prefix at generation N with its outlet.
    versions = {prefix: Version(n, outlet) for prefix, outlet in
                ((parse_prefix(p), o) for p, o in COVER_ROUTES)}
    from cedarfib import segments
    segment = segments.write(root, versions, n)
    ref = segment.ref
    manifest = Manifest(uuid.uuid4().hex, generation=1, through=n, runs=(ref,))
    save_manifest(root, manifest)
    return root, n, wal.stat().st_size


def time_p1_inproc(root: Path) -> dict:
    outer, app = [], []
    for _ in range(INPROC_REPS):
        cold_evict(root)
        t0 = time.perf_counter()
        volume = Volume(root)
        outer_ms = (time.perf_counter() - t0) * 1000
        app_ms = volume.restart["elapsed_ms"]
        receipts = len(volume.receipts)
        replayed = volume.restart["replayed"]
        volume.close()
        outer.append(outer_ms)
        app.append(app_ms)
    return {"outer_constructor_ms": stats(outer), "app_init_ms": stats(app),
            "receipts_seen": receipts, "replayed": replayed}


def time_p1_subprocess(root: Path, label: str) -> dict:
    ready, app = [], []
    for r in range(SUBPROC_REPS):
        cold_evict(root)
        server = ServerProcess(root, tag=f"sweep-{label}-{r}")
        server.start()
        try:
            ready.append(server.ready_ms)
            state = server.state()
            app.append(state["restart"]["elapsed_ms"])
            assert state["restart"]["replayed"] == 0
        finally:
            server.stop()
    return {"spawn_to_ready_ms": stats(ready), "app_init_ms": stats(app)}


def time_p2_model(root: Path) -> dict:
    samples = []
    receipts_count = None
    mode = None
    for _ in range(INPROC_REPS):
        cold_evict(root)
        t0 = time.perf_counter()
        recovered = policy_lab.recover_b(root)
        samples.append((time.perf_counter() - t0) * 1000)
        receipts_count = len(recovered.receipts)
        mode = recovered.mode
    return {"recover_b_ms": stats(samples), "receipts": receipts_count, "mode": mode}


def main():
    results = []
    env_note = {"inproc_reps": INPROC_REPS, "subprocess_reps": SUBPROC_REPS,
                "targets_kib": TARGETS_KIB}
    for kib in TARGETS_KIB:
        label = f"k{kib}"
        print(f"=== sweep target {kib} KiB ===", flush=True)
        p1_root, n, wal_bytes = build_p1_fixture(label, kib)
        print(f"  built P1: frames={n} wal={wal_bytes} bytes", flush=True)

        p1_in = time_p1_inproc(p1_root)
        print(f"  P1 in-proc app_init median={p1_in['app_init_ms']['median_ms']}ms "
              f"max={p1_in['app_init_ms']['max_ms']}ms", flush=True)

        p1_sub = time_p1_subprocess(p1_root, label)
        print(f"  P1 subprocess ready median={p1_sub['spawn_to_ready_ms']['median_ms']}ms", flush=True)

        p2_root = SWEEP_ROOT / f"p2-{label}"
        material = policy_lab.materialize_policy_b(p1_root, p2_root)
        # Correctness: P2 receipt map must equal the shipped P1 recovery map
        # of the ORIGINAL full-WAL fixture (the transformed P2 wal is anchored
        # and is intentionally unreadable by the shipped P1 walker).
        _m, p1_restart = policy_lab.p1_recovery_snapshot(p1_root)
        p2_rec = policy_lab.recover_b(p2_root)
        receipts_match = p1_restart.receipts == p2_rec.receipts
        p2_timing = time_p2_model(p2_root)
        print(f"  P2 materialize mode={material['mode']} index={material['receipt_index_bytes']}B "
              f"wal {material['wal_before_bytes']}->{material['wal_after_bytes']}B "
              f"receipts_match={receipts_match} recover_b median={p2_timing['recover_b_ms']['median_ms']}ms",
              flush=True)

        results.append({
            "target_kib": kib,
            "label": label,
            "frames": n,
            "wal_bytes": wal_bytes,
            "wal_mib": round(wal_bytes / 1024 / 1024, 3),
            "p1_inproc": p1_in,
            "p1_subprocess": p1_sub,
            "p2_materialize": material,
            "p2_correctness_receipts_match_p1": receipts_match,
            "p2_recovery": p2_timing,
        })

    # Locate the 500 ms crossover on P1 in-proc median app init by interpolation.
    curve = [(r["wal_mib"], r["p1_inproc"]["app_init_ms"]["median_ms"], r["frames"]) for r in results]
    crossover = None
    for (x0, y0, n0), (x1, y1, n1) in zip(curve, curve[1:]):
        if y0 <= 500 < y1:
            frac = (500 - y0) / (y1 - y0)
            crossover = {"at_wal_mib": round(x0 + frac * (x1 - x0), 2),
                         "at_frames": round(n0 + frac * (n1 - n0)),
                         "bracket_ms": [y0, y1]}
            break
    out = {"environment": env_note, "curve": curve, "crossover_500ms_p1_median": crossover,
           "results": results}
    write_json("sweep-recovery.json", out)
    print(json.dumps({"curve": curve, "crossover": crossover}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
