"""Measure time-to-accept and old-receipt reachability on the two volumes.

Two measurement layers:
  A. Golden volumes, N cold-ish restarts each, GET-only plus non-mutating
     idempotent retries / collision attempts. Reports process-spawn -> ready
     banner, the application's own Volume-init recovery elapsed_ms (which
     covers manifest verify + full WAL walk + receipt rebuild + orphan sweep),
     and end-to-end reachability of stratified historical receipts and the
     identical final probe hits.
  B. Fresh byte copies per iteration for a real timed first publish
     (spawn -> 201), so the golden evidence volumes never gain frames.
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from cedarlab import (
    COPY_ROOT, SAMPLE_ADDRESSES, TARGET_RECOVERY_MS, ServerProcess,
    cold_evict, copy_volume, read_json, stats, write_json,
)
from cedarfib.journal import Journal
from cedarfib.manifest import load as load_manifest
from cedarfib.replay import recover

RESTARTS = 9
ACCEPT_CLONES = 4
RECEIPT_SAMPLE = 24


def expected_receipts(volume: Path) -> dict:
    """Run the real P1 recovery once (read-only on a stopped volume)."""
    manifest = load_manifest(volume)
    restarted = recover(volume, manifest, Journal(volume))
    return {request: receipt.wire() for request, receipt in restarted.receipts.items()}, restarted


def stratified_ids(receipts: dict, extra: list[str], k: int) -> list[str]:
    ids = list(receipts.keys())
    picked = {ids[0], ids[-1]}
    if len(ids) > 2:
        for i in range(k):
            idx = round(i * (len(ids) - 1) / max(1, k - 1))
            picked.add(ids[idx])
    for item in extra:
        if item in receipts:
            picked.add(item)
    return [rid for rid in ids if rid in picked]  # preserve revision order


def measure_golden(role: str, build: dict) -> dict:
    volume = Path(build["volume"])
    expected, restarted = expected_receipts(volume)
    assert restarted.revision == build["final_revision"]
    assert restarted.recovered == 0, restarted

    witness_ids = [w["request"] for w in build["witnesses"]]
    receipt_ids = stratified_ids(expected, witness_ids, RECEIPT_SAMPLE)
    expected_probe_hits = {p["address"]: tuple(p["hit"]) for p in build["final_probes"]}
    witness_by_id = {w["request"]: w for w in build["witnesses"]}

    runs = []
    for r in range(RESTARTS):
        evict = cold_evict(volume)
        server = ServerProcess(volume, tag=f"restart-{role}-{r}")
        run = {"iteration": r, "cold_evict": evict}
        try:
            server.start()
            run["spawn_to_ready_ms"] = round(server.ready_ms, 3)

            t0 = time.perf_counter()
            state = server.state()
            run["state_call_ms"] = round((time.perf_counter() - t0) * 1000, 3)
            run["app_init_elapsed_ms"] = state["restart"]["elapsed_ms"]
            run["restart_facts"] = state["restart"]
            run["wal_bytes"] = state["wal_bytes"]
            run["receipts_count"] = state["receipts"]
            run["revision"] = state["revision"]
            run["through"] = state["through"]
            assert state["restart"]["replayed"] == 0, (role, r, state["restart"])
            assert state["wal_bytes"] == build["wal"]["bytes"]

            # --- historical receipt reachability over real HTTP -------------
            receipt_checks = []
            ok_count = 0
            latencies = []
            for rid in receipt_ids:
                cr = server.receipt(rid)
                latencies.append(cr.elapsed_ms)
                want = expected[rid]
                ok = cr.status == 200 and cr.body == want
                ok_count += int(ok)
                receipt_checks.append({"request": rid, "revision": want["revision"],
                                       "status": cr.status, "ok": ok,
                                       "http_ms": round(cr.elapsed_ms, 3),
                                       "mismatch": None if ok else {"got": cr.body, "want": want,
                                                                     "error": cr.error}})
            run["receipts_checked"] = len(receipt_ids)
            run["receipts_ok"] = ok_count
            run["receipt_http_ms"] = stats(latencies)
            run["receipt_failures"] = [c for c in receipt_checks if not c["ok"]]

            # --- non-mutating idempotent retries with exact original bytes --
            retry_checks = []
            for wid in (witness_ids[0], witness_ids[-1]):
                w = witness_by_id[wid]
                rr = server.call("publish", w["payload"], expected=200)
                ok = rr.body.get("repeated") is True and rr.body.get("revision") == w["receipt"]["revision"]
                retry_checks.append({"request": wid, "ok": ok, "revision": rr.body.get("revision"),
                                     "expected_revision": w["receipt"]["revision"],
                                     "http_ms": round(rr.elapsed_ms, 3)})
            run["retry_checks"] = retry_checks

            # --- same id / different content after a cold restart ----------
            seed_w = witness_by_id[witness_ids[0]]
            collision_payload = {"base": state["revision"], "request": seed_w["request"],
                                 "changes": [{"prefix": "198.51.100.128/25", "outlet": "amber"}]}
            col = server.call("publish", collision_payload, expected=409)
            run["collision"] = {"status": col.status, "code": col.body.get("code"),
                                "revision": col.body.get("revision"),
                                "ok": col.body.get("code") == "request-reused"
                                      and col.body.get("revision") == 1}

            # --- identical final forwarding hits ----------------------------
            probe_checks = []
            probe_ok = 0
            for address in SAMPLE_ADDRESSES:
                pr = server.probe(address)
                hit = (pr.body["match"]["prefix"], pr.body["match"]["outlet"]) if pr.body.get("match") else (None, None)
                ok = hit == expected_probe_hits[address]
                probe_ok += int(ok)
                probe_checks.append({"address": address, "hit": list(hit), "ok": ok})
            run["probes_checked"] = len(SAMPLE_ADDRESSES)
            run["probes_ok"] = probe_ok
            run["probe_failures"] = [p for p in probe_checks if not p["ok"]]
        finally:
            server.stop()
        run["complete"] = (run.get("receipts_ok") == run.get("receipts_checked")
                           and all(c["ok"] for c in run.get("retry_checks", []))
                           and run.get("collision", {}).get("ok")
                           and run.get("probes_ok") == run.get("probes_checked"))
        runs.append(run)
        print(f"[{role}] restart {r+1}/{RESTARTS} ready={run.get('spawn_to_ready_ms')}ms "
              f"app_init={run.get('app_init_elapsed_ms')}ms receipts={run.get('receipts_ok')}/{run.get('receipts_checked')} "
              f"probes={run.get('probes_ok')}/{run.get('probes_checked')} complete={run['complete']}")

    ready_values = [r["spawn_to_ready_ms"] for r in runs if "spawn_to_ready_ms" in r]
    init_values = [r["app_init_elapsed_ms"] for r in runs if "app_init_elapsed_ms" in r]
    all_complete = all(r["complete"] for r in runs)
    summary = {
        "role": role,
        "volume": str(volume),
        "wal_bytes": build["wal"]["bytes"],
        "wal_frames": build["wal"]["frames"],
        "restarts": RESTARTS,
        "receipt_ids_per_run": len(receipt_ids),
        "receipt_id_sample": receipt_ids,
        "all_runs_complete": all_complete,
        "spawn_to_ready_ms": stats(ready_values),
        "app_volume_init_ms": stats(init_values),
        "target_500ms": {
            "ready_median_within": stats(ready_values).get("median_ms", 9e9) <= TARGET_RECOVERY_MS,
            "ready_max_within": stats(ready_values).get("max_ms", 9e9) <= TARGET_RECOVERY_MS,
            "app_init_median_within": stats(init_values).get("median_ms", 9e9) <= TARGET_RECOVERY_MS,
            "app_init_max_within": stats(init_values).get("max_ms", 9e9) <= TARGET_RECOVERY_MS,
        },
        "runs": runs,
    }
    write_json(f"startup-{role}.json", summary)
    return summary


def measure_accept_clones(role: str, build: dict) -> dict:
    golden = Path(build["volume"])
    clones = []
    for r in range(ACCEPT_CLONES):
        clone = COPY_ROOT / f"accept-{role}-{r}"
        copy_volume(golden, clone)
        evict = cold_evict(clone)
        server = ServerProcess(clone, tag=f"accept-{role}-{r}")
        t0 = time.perf_counter()
        try:
            server.start()
            ready_ms = server.ready_ms
            # The publisher knows its current base from the last observed state;
            # the clone is byte-identical to the golden final volume.
            request = f"handover-{role}-{r}-{time.time_ns()}"
            pub = server.publish(build["final_revision"], request,
                                  [{"prefix": "198.51.100.192/27", "outlet": "cedar"}],
                                  expected=201)
            spawn_to_publish_ms = (time.perf_counter() - t0) * 1000
            receipt = server.receipt(request, expected=200)
            state = server.state()
            clones.append({
                "iteration": r,
                "cold_evict": evict,
                "spawn_to_ready_ms": round(ready_ms, 3),
                "publish_http_ms": round(pub.elapsed_ms, 3),
                "spawn_to_first_publish_201_ms": round(spawn_to_publish_ms, 3),
                "publish_revision": pub.body["revision"],
                "receipt_after_publish_ok": receipt.status == 200
                                              and receipt.body["request"] == request,
                "state_replayed_after_publish": state["restart"]["replayed"],
                "clone_dir_bytes": sum(p.stat().st_size for p in clone.rglob("*") if p.is_file()),
            })
        finally:
            server.stop()
        shutil.rmtree(clone, ignore_errors=True)
        print(f"[{role}] accept-clone {r+1}/{ACCEPT_CLONES} "
              f"spawn->ready={clones[-1]['spawn_to_ready_ms']}ms "
              f"spawn->201={clones[-1]['spawn_to_first_publish_201_ms']}ms "
              f"publish_http={clones[-1]['publish_http_ms']}ms")

    total = [c["spawn_to_first_publish_201_ms"] for c in clones]
    ready = [c["spawn_to_ready_ms"] for c in clones]
    pub = [c["publish_http_ms"] for c in clones]
    result = {"role": role, "clones": clones,
              "spawn_to_first_publish_201_ms": stats(total),
              "spawn_to_ready_ms_clones": stats(ready),
              "publish_http_ms": stats(pub),
              "all_receipts_ok": all(c["receipt_after_publish_ok"] for c in clones)}
    write_json(f"accept-{role}.json", result)
    return result


def main():
    pair = read_json("build-pair.json")
    out = {"target_recovery_ms": TARGET_RECOVERY_MS, "roles": {}}
    for role in ("short", "long"):
        build = read_json(f"build-{role}.json")
        golden = measure_golden(role, build)
        accept = measure_accept_clones(role, build)
        out["roles"][role] = {"golden_restart": {
            "spawn_to_ready_ms": golden["spawn_to_ready_ms"],
            "app_volume_init_ms": golden["app_volume_init_ms"],
            "all_runs_complete": golden["all_runs_complete"],
            "target_500ms": golden["target_500ms"],
        }, "accept_clones": {
            "spawn_to_first_publish_201_ms": accept["spawn_to_first_publish_201_ms"],
            "publish_http_ms": accept["publish_http_ms"],
            "all_receipts_ok": accept["all_receipts_ok"],
        }}
    write_json("startup-summary.json", out)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
