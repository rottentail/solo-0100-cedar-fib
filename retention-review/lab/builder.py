"""Build isolated comparison volumes through the real Cedar FIB HTTP service.

The short and long volumes execute the SAME covering schedule over the SAME
canonical cover set and finish with the SAME prefix->outlet table. They differ
only in the number of covering generations (and therefore WAL length).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from cedarlab import (
    COVER_CHANGES, SAMPLE_ADDRESSES, ServerProcess, VOL_ROOT, dir_size,
    probe_hit, route_map, wal_inventory, write_json,
)


def build_cover_volume(role: str, n_rounds: int, cp_every: int,
                       lab_root_volumes: Path | None = None,
                       keep_server_log: bool = True) -> dict:
    volumes = Path(lab_root_volumes) if lab_root_volumes else VOL_ROOT
    volume = volumes / role
    if volume.exists():
        import shutil
        shutil.rmtree(volume)
    volume.mkdir(parents=True, exist_ok=True)

    events: list[dict] = []
    publish_timings: list[float] = []
    witnesses: list[dict] = []
    maintenance_events: list[dict] = []

    server = ServerProcess(volume, tag=f"build-{role}")
    server.start()
    try:
        # --- generation 1: seed release carrying the full final cover set ---
        seed_request = f"{role}-seed"
        seed_payload = {"base": 0, "request": seed_request, "changes": COVER_CHANGES}
        seed = server.call("publish", seed_payload, expected=201)
        assert seed.body["revision"] == 1
        rev = 1
        publish_timings.append(seed.elapsed_ms)
        seed_receipt = {k: seed.body[k] for k in ("revision", "request", "digest", "count")}
        witnesses.append({"kind": "seed", "request": seed_request,
                          "payload": seed_payload, "receipt": seed_receipt,
                          "http_ms": round(seed.elapsed_ms, 3)})
        events.append({"step": "seed", "revision": 1, "request": seed_request})

        boundary_ids: dict[int, str] = {}
        milestone_ids: dict[str, str] = {}

        # --- covering rounds: same canonical prefixes, fresh request ids ----
        for i in range(1, n_rounds + 1):
            request = f"{role}-cover-{i:06d}"
            payload = {"base": rev, "request": request, "changes": COVER_CHANGES}
            result = server.publish(rev, request, COVER_CHANGES, expected=201)
            rev = result.body["revision"]
            publish_timings.append(result.elapsed_ms)
            if i in (1, n_rounds // 4, n_rounds // 2, (3 * n_rounds) // 4, n_rounds):
                witnesses.append({
                    "kind": "cover-milestone", "round": i, "request": request,
                    "payload": payload,
                    "receipt": {k: result.body[k] for k in ("revision", "request", "digest", "count")},
                    "http_ms": round(result.elapsed_ms, 3)})
                milestone_ids[str(i)] = request

            if i % cp_every == 0:
                job = server.maintain("checkpoint")
                state = server.state()
                maintenance_events.append({
                    "at_round": i, "action": "checkpoint", "job": job,
                    "state_after": {"revision": state["revision"], "through": state["through"],
                                    "active": state["active"], "layers": len(state["layers"]),
                                    "wal_bytes": state["wal_bytes"],
                                    "restart_replayed": state["restart"]["replayed"]}})
                boundary_ids[rev] = request
                if len(state["layers"]) >= 3:
                    compact = server.maintain("compact")
                    state2 = server.state()
                    maintenance_events.append({
                        "at_round": i, "action": "compact", "job": compact,
                        "state_after": {"revision": state2["revision"], "through": state2["through"],
                                        "active": state2["active"], "layers": len(state2["layers"]),
                                        "wal_bytes": state2["wal_bytes"]}})

        # --- final flush + compaction so manifest boundary equals head ------
        final_cp = server.maintain("checkpoint")
        final_compact = server.maintain("compact")
        state = server.state()
        maintenance_events.append({"at_round": n_rounds, "action": "final-checkpoint", "job": final_cp,
                                   "state_after": {"revision": state["revision"], "through": state["through"],
                                                   "active": state["active"], "layers": len(state["layers"]),
                                                   "wal_bytes": state["wal_bytes"]}})
        maintenance_events.append({"at_round": n_rounds, "action": "final-compact", "job": final_compact,
                                   "state_after": {"revision": state["revision"], "through": state["through"],
                                                   "active": state["active"], "layers": len(state["layers"]),
                                                   "wal_bytes": state["wal_bytes"]}})

        # --- idempotent retry of the very first submission (same bytes) -----
        retry = server.call("publish", seed_payload, expected=200)
        assert retry.body["repeated"] is True and retry.body["revision"] == 1
        seed_retry_live = {"status": retry.status, "body": retry.body, "http_ms": round(retry.elapsed_ms, 3)}

        # --- same request id, different content: must be 409 ---------------
        collision_payload = {"base": rev, "request": seed_request,
                             "changes": [{"prefix": "198.51.100.128/25", "outlet": "amber"}]}
        collision = server.call("publish", collision_payload, expected=409)
        seed_collision_live = {"status": collision.status, "body": collision.body,
                               "http_ms": round(collision.elapsed_ms, 3)}

        # Retry one boundary-era milestone request verbatim.
        mid_witness = witnesses[1] if len(witnesses) > 1 else witnesses[0]
        mid_retry = server.call("publish", mid_witness["payload"], expected=200)
        mid_retry_ok = (mid_retry.body["repeated"] is True
                        and mid_retry.body["revision"] == mid_witness["receipt"]["revision"])

        # --- final identical forwarding view ------------------------------
        table = server.table()
        probes = []
        for address in SAMPLE_ADDRESSES:
            pr = server.probe(address)
            probes.append({"address": address, "revision": pr.body["revision"],
                           "hit": probe_hit(pr.body), "raw_match": pr.body.get("match")})
        final_state = state
        final_table = table
    finally:
        server.stop()

    inventory = wal_inventory(volume / "cedar.wal")
    files = sorted(
        ({"name": p.name, "bytes": p.stat().st_size}
         for p in volume.iterdir() if p.is_file()),
        key=lambda item: item["name"],
    )
    summary = {
        "role": role,
        "volume": str(volume),
        "config": {"n_rounds": n_rounds, "cp_every": cp_every,
                   "cover_prefixes": len(COVER_CHANGES),
                   "frame_body_example_bytes": len(json.dumps(
                       {"base": 0, "request": f"{role}-cover-000001", "changes": COVER_CHANGES},
                       ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())},
        "final_revision": final_state["revision"],
        "final_through": final_state["through"],
        "final_active": final_state["active"],
        "final_layers": final_state["layers"],
        "receipts_in_memory": final_state["receipts"],
        "wal": inventory,
        "volume_dir_bytes": dir_size(volume),
        "files": files,
        "publish_http_ms": {
            "n": len(publish_timings),
            "min": round(min(publish_timings), 3),
            "median": round(sorted(publish_timings)[len(publish_timings) // 2], 3),
            "p95": round(sorted(publish_timings)[int(0.95 * (len(publish_timings) - 1))], 3),
            "max": round(max(publish_timings), 3),
            "sum_s": round(sum(publish_timings) / 1000, 3),
        },
        "maintenance_events": maintenance_events,
        "witnesses": witnesses,
        "seed_retry_live": seed_retry_live,
        "seed_collision_live": seed_collision_live,
        "mid_retry_ok": mid_retry_ok,
        "final_route_map": route_map(final_table),
        "final_table_sha256": final_table["sha256"],
        "final_table_revision": final_table["table"]["revision"],
        "final_probes": probes,
        "final_state_restart_facts": None,  # filled by a clean restart in measure phase
    }
    write_json(f"build-{role}.json", summary)
    return summary


def build_pair() -> dict:
    short = build_cover_volume(role="short", n_rounds=70, cp_every=24)
    long = build_cover_volume(role="long", n_rounds=3600, cp_every=450)

    # Strict equivalence of the forwarding rules (prefix -> outlet), and of
    # every sampled LPM hit (hit prefix + outlet). Published generation numbers
    # are expected to differ because history lengths differ.
    map_equal = short["final_route_map"] == long["final_route_map"]
    probe_pairs = []
    probes_equal = True
    for ps, pl in zip(short["final_probes"], long["final_probes"]):
        same = ps["hit"] == pl["hit"] and ps["address"] == pl["address"]
        probes_equal = probes_equal and same
        probe_pairs.append({"address": ps["address"], "short_hit": ps["hit"],
                            "long_hit": pl["hit"], "equal": same,
                            "short_revision": ps["revision"], "long_revision": pl["revision"]})
    assert map_equal, "final route maps differ between the two isolated volumes"
    assert probes_equal, "sample probe hits differ between the two isolated volumes"
    pair = {
        "short": {"volume": short["volume"], "wal_bytes": short["wal"]["bytes"],
                  "wal_frames": short["wal"]["frames"],
                  "final_revision": short["final_revision"]},
        "long": {"volume": long["volume"], "wal_bytes": long["wal"]["bytes"],
                 "wal_frames": long["wal"]["frames"],
                 "final_revision": long["final_revision"]},
        "final_route_map_equal": map_equal,
        "sample_probe_hits_equal": probes_equal,
        "probe_pairs": probe_pairs,
        "size_ratio_wal": round(long["wal"]["bytes"] / max(1, short["wal"]["bytes"]), 2),
    }
    write_json("build-pair.json", pair)
    print(json.dumps(pair, ensure_ascii=False, indent=2))
    return pair


if __name__ == "__main__":
    build_pair()
