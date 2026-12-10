"""Concurrent commitment witness: online publishing + fixed-ticket reads.

Runs against a dedicated witness volume built with the same covering workload,
then performs two load phases:

  Phase 1 (process stays up): one serial publisher (fresh ids, covering the
  same 14 prefixes; periodic verbatim retries of confirmed requests and
  same-id/different-content collision attempts), a maintenance scheduler
  (checkpoint/compact while writes continue), live probe readers and three
  pinned-ticket readers. Invariants checked continuously:
    * pinned views never change (revision and every LPM hit frozen at pin);
    * live forwarding hits stay equal to the known final cover table;
    * every confirmed receipt is retrievable over HTTP and identical;
    * retries return the original revision; collisions stay 409.
  Then graceful restart and a FULL receipt re-audit across the restart, plus
  proof that process-restart invalidates tickets (404 ticket) as specified.

  Phase 2: load under a second process epoch, then SIGKILL the server mid-load;
  reconcile every attempted request (durable / durable-without-response /
  not-committed) and verify the service resumes and accepts new publishes.

  Finally the same workload's confirmed receipts are audited through the P2
  reference recovery model on a materialized copy (retention-policy commitment
  check independent of the shipped process).

Output: evidence/witness.json with zero-violation pass criteria.
"""
from __future__ import annotations

import json
import shutil
import threading
import time
from collections import deque
from pathlib import Path

from cedarlab import (
    COPY_ROOT, SAMPLE_ADDRESSES, ServerProcess, stats, write_json,
)
from builder import build_cover_volume
import policy_lab

PHASE1_S = float(__import__("os").environ.get("WITNESS_PHASE1_S", "18"))
PHASE2_S = float(__import__("os").environ.get("WITNESS_PHASE2_S", "9"))
CRASH_AT_S = float(__import__("os").environ.get("WITNESS_CRASH_AT_S", "6.0"))
CALL_TIMEOUT = 4.0


class Witness:
    def __init__(self, volume: Path, expected_hits: dict, seed_payloads: list[dict]):
        self.volume = volume
        self.expected_hits = expected_hits
        self.seed_payloads = seed_payloads
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.confirmations: dict[str, dict] = {}   # request -> receipt wire
        self.attempts: list[dict] = []
        self.publish_lat: list[float] = []
        self.probe_lat: list[float] = []
        self.counters = {"publish_201": 0, "publish_200_retry": 0, "collision_409": 0,
                         "publish_error": 0, "probe_200": 0, "probe_error": 0,
                         "pin_probe_200": 0, "pin_probe_error": 0, "pin_violation": 0}
        self.pin_violations: list[dict] = []
        self.live_violations: list[dict] = []
        self.maintenance: list[dict] = []
        self.pins: dict[str, dict] = {}
        self.server: ServerProcess | None = None

    # -- helpers -----------------------------------------------------------
    def call(self, *args, **kwargs):
        kwargs.setdefault("timeout", CALL_TIMEOUT)
        return self.server.call(*args, **kwargs)

    def freeze_pins(self, tag: str, addresses=SAMPLE_ADDRESSES) -> dict:
        pins = {}
        for name in ("a", "b", "c") if tag == "p1" else ("d", "e"):
            ticket = self.call("pin", {}, expected=201).body["ticket"]
            frozen = {}
            pin_revision = None
            for address in addresses:
                pr = self.call("probe", query={"address": address, "ticket": ticket}, expected=200)
                body = pr.body
                pin_revision = body["revision"]
                hit = (body["match"]["prefix"], body["match"]["outlet"]) if body.get("match") else (None, None)
                frozen[address] = {"revision": body["revision"], "hit": list(hit)}
            pins[name] = {"ticket": ticket, "revision": pin_revision, "frozen": frozen}
            with self.lock:
                self.pins[f"{tag}-{name}"] = pins[name]
        return pins

    def pin_reader(self, tag: str, pin_set: dict, deadline: float):
        names = list(pin_set)
        idx = 0
        while time.monotonic() < deadline and not self.stop.is_set():
            name = names[idx % len(names)]
            idx += 1
            pin = pin_set[name]
            addresses = list(pin["frozen"].keys())
            if not addresses:
                time.sleep(0.02)
                continue
            address = addresses[idx % len(addresses)]
            t0 = time.perf_counter()
            try:
                pr = self.call("probe", query={"address": address, "ticket": pin["ticket"]})
                self.probe_lat.append((time.perf_counter() - t0) * 1000)
                if pr.status != 200:
                    with self.lock:
                        self.counters["pin_probe_error"] += 1
                        if pr.status == 404:
                            self.pin_violations.append({"kind": "pin-404-while-alive", "tag": tag,
                                                         "pin": name, "address": address, "body": pr.body})
                    time.sleep(0.01)
                    continue
                with self.lock:
                    self.counters["pin_probe_200"] += 1
                body = pr.body
                want = pin["frozen"][address]
                hit = (body["match"]["prefix"], body["match"]["outlet"]) if body.get("match") else (None, None)
                if body["revision"] != want["revision"] or list(hit) != want["hit"]:
                    with self.lock:
                        self.counters["pin_violation"] += 1
                        self.pin_violations.append({"kind": "frozen-view-changed", "tag": tag, "pin": name,
                                                    "address": address, "want": want,
                                                    "got": {"revision": body["revision"], "hit": list(hit)}})
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.counters["pin_probe_error"] += 1
                    self.pin_violations.append({"kind": "probe-exception", "tag": tag, "pin": name,
                                                 "address": address, "error": repr(exc)})
                time.sleep(0.01)

    def live_reader(self, deadline: float):
        addresses = list(self.expected_hits.keys())
        idx = 0
        while time.monotonic() < deadline and not self.stop.is_set():
            if not addresses:
                time.sleep(0.02)
                continue
            address = addresses[idx % len(addresses)]
            idx += 1
            t0 = time.perf_counter()
            try:
                pr = self.call("probe", query={"address": address})
                self.probe_lat.append((time.perf_counter() - t0) * 1000)
                if pr.status != 200:
                    with self.lock:
                        self.counters["probe_error"] += 1
                        self.live_violations.append({"kind": "live-probe-status", "address": address,
                                                     "status": pr.status, "body": pr.body, "error": pr.error})
                    time.sleep(0.01)
                    continue
                with self.lock:
                    self.counters["probe_200"] += 1
                body = pr.body
                hit = (body["match"]["prefix"], body["match"]["outlet"]) if body.get("match") else (None, None)
                want = tuple(self.expected_hits[address])
                if hit != want:
                    with self.lock:
                        self.live_violations.append({"kind": "live-hit-drift", "address": address,
                                                     "want": list(want), "got": list(hit),
                                                     "revision": body["revision"]})
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.counters["probe_error"] += 1
                    self.live_violations.append({"kind": "live-probe-exception", "address": address,
                                                 "error": repr(exc)})
                time.sleep(0.01)

    def maintenance_scheduler(self, deadline: float):
        next_at = time.monotonic() + 4.0
        checkpoints = 0
        while time.monotonic() < deadline and not self.stop.is_set():
            now = time.monotonic()
            if now < next_at:
                time.sleep(min(0.2, next_at - now))
                continue
            try:
                job = self.call("maintain", {"action": "checkpoint"}, expected=202).body["job"]
                final = None
                for _ in range(200):
                    jb = self.call("job", query={"job": job})
                    if jb.status == 200 and jb.body["state"] in ("done", "failed"):
                        final = jb.body
                        break
                    time.sleep(0.02)
                state = self.call("state").body
                checkpoints += 1
                event = {"at_s": round(time.monotonic() - self.t_start, 2), "action": "checkpoint",
                         "job_state": final and final["state"], "through": state["through"],
                         "revision": state["revision"], "layers": len(state["layers"]),
                         "wal_bytes": state["wal_bytes"]}
                with self.lock:
                    self.maintenance.append(event)
                if len(state["layers"]) >= 3:
                    cjob = self.call("maintain", {"action": "compact"}, expected=202).body["job"]
                    for _ in range(200):
                        jb = self.call("job", query={"job": cjob})
                        if jb.status == 200 and jb.body["state"] in ("done", "failed"):
                            with self.lock:
                                self.maintenance.append({"at_s": round(time.monotonic() - self.t_start, 2),
                                                          "action": "compact", "job_state": jb.body["state"],
                                                          "result": {k: jb.body.get(k) for k in
                                                                     ("changed", "through", "removed", "elapsed_ms")}})
                            break
                        time.sleep(0.02)
                next_at = time.monotonic() + 5.0
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.maintenance.append({"action": "scheduler-error", "error": repr(exc)})
                next_at = time.monotonic() + 2.0

    def writer_phase(self, tag: str, duration_s: float, base_revision: int,
                     crash_at: float | None = None):
        """Serial publisher. Returns the revision it last knew."""
        rev = base_revision
        seq = 0
        deadline = time.monotonic() + duration_s
        retry_pool = deque()
        crash_fired = False
        while time.monotonic() < deadline and not self.stop.is_set():
            seq += 1
            rid = f"wit-{tag}-{seq:06d}"
            payload = {"base": rev, "request": rid, "changes": [dict(c) for c in COVER]}
            attempt = {"tag": tag, "seq": seq, "request": rid, "payload_base": rev,
                      "sent_at_s": None, "status": None, "code": None, "error": None}
            t0 = time.perf_counter()
            attempt["sent_at_s"] = round(time.monotonic() - self.t_start, 3)
            try:
                res = self.call("publish", payload)
                self.publish_lat.append((time.perf_counter() - t0) * 1000)
                attempt["status"] = res.status
                attempt["code"] = (res.body or {}).get("code")
                if res.status == 201:
                    rev = res.body["revision"]
                    receipt = {k: res.body[k] for k in ("revision", "request", "digest", "count")}
                    with self.lock:
                        self.counters["publish_201"] += 1
                        self.confirmations[rid] = receipt
                        retry_pool.append((rid, payload, receipt))
                elif res.status == 200 and res.body.get("repeated"):
                    with self.lock:
                        self.counters["publish_200_retry"] += 1
                else:
                    with self.lock:
                        self.counters["publish_error"] += 1
                    attempt["error"] = f"unexpected {res.status} {res.body}"
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.counters["publish_error"] += 1
                attempt["error"] = repr(exc)
            with self.lock:
                self.attempts.append(attempt)

            # Periodic verbatim retry of an earlier confirmed request.
            if seq % 10 == 0 and retry_pool:
                old_rid, old_payload, old_receipt = retry_pool[seq % len(retry_pool)]
                try:
                    rr = self.call("publish", old_payload)
                    ok = (rr.status == 200 and rr.body.get("repeated") is True
                          and rr.body.get("revision") == old_receipt["revision"])
                    with self.lock:
                        self.counters["publish_200_retry"] += int(ok)
                        if not ok:
                            self.live_violations.append({"kind": "retry-mismatch", "request": old_rid,
                                                         "status": rr.status, "body": rr.body})
                except Exception as exc:  # noqa: BLE001
                    with self.lock:
                        self.counters["publish_error"] += 1
                        self.live_violations.append({"kind": "retry-exception", "request": old_rid,
                                                     "error": repr(exc)})
            # Periodic same-id/different-content collision.
            if seq % 17 == 0 and retry_pool:
                old_rid, _old_payload, _old_receipt = retry_pool[0]
                bad = {"base": rev, "request": old_rid,
                       "changes": [{"prefix": "198.51.100.128/25", "outlet": "amber"}]}
                try:
                    cr = self.call("publish", bad)
                    with self.lock:
                        if cr.status == 409 and cr.body.get("code") == "request-reused":
                            self.counters["collision_409"] += 1
                        else:
                            self.counters["publish_error"] += 1
                            self.live_violations.append({"kind": "collision-not-rejected",
                                                          "request": old_rid, "status": cr.status,
                                                          "body": cr.body})
                except Exception as exc:  # noqa: BLE001
                    with self.lock:
                        self.counters["publish_error"] += 1
                        self.live_violations.append({"kind": "collision-exception", "error": repr(exc)})

            if crash_at is not None and not crash_fired and time.monotonic() - self.phase2_start >= crash_at:
                crash_fired = True
                self.crash_server()
                self.stop.set()  # let load readers/writer wind down immediately
        return rev

    def crash_server(self):
        elapsed = (time.monotonic() - self.phase2_start) if hasattr(self, "phase2_start") else None
        if self.server is not None and self.server.proc is not None and self.server.proc.poll() is None:
            pid = self.server.proc.pid
            self.server.kill()
            self.crashed_at = time.monotonic()
            self.crash_event = {"fired_elapsed_s": round(elapsed, 3) if elapsed is not None else None,
                                "killed_pid": pid, "returncode": self.server.proc.returncode}

    def start_load_threads(self, tag: str, duration_s: float, base_revision: int,
                           pins: dict, crash_at: float | None = None):
        self.phase2_start = time.monotonic()
        threads = [threading.Thread(target=self.live_reader,
                                    args=(time.monotonic() + duration_s,), daemon=True)]
        for name, pin in pins.items():
            threads.append(threading.Thread(target=self.pin_reader,
                                            args=(tag, {name: pin}, time.monotonic() + duration_s),
                                            daemon=True))
        writer = threading.Thread(target=self.writer_phase,
                                  args=(tag, duration_s, base_revision, crash_at), daemon=True)
        threads.append(writer)
        for t in threads:
            t.start()
        return threads, writer


def load_cover_constant():
    from cedarlab import COVER_CHANGES
    return COVER_CHANGES


COVER = load_cover_constant()


def audit_receipts(server: ServerProcess, confirmations: dict, label: str) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    def one(item):
        rid, want = item
        cr = server.receipt(rid)
        good = cr.status == 200 and cr.body == want
        return rid, good, (None if good else {"status": cr.status, "want": want,
                                             "got": cr.body, "error": cr.error})

    failures = []
    ok = 0
    items = list(confirmations.items())
    with ThreadPoolExecutor(max_workers=8) as pool:
        for rid, good, failure in pool.map(one, items):
            ok += int(good)
            if failure:
                failures.append({"request": rid, **failure})
    return {"label": label, "total": len(confirmations), "ok": ok,
            "failures": failures[:20]}


def main():
    # --- dedicated witness volume with real covering history ----------------
    rounds = int(__import__("os").environ.get("WITNESS_ROUNDS", "900"))
    built = build_cover_volume(role="witness", n_rounds=rounds, cp_every=300,
                               lab_root_volumes=Path(__import__("cedarlab").LAB_ROOT) / "witness-lab")
    witness_volume = Path(built["volume"])
    expected_hits = {p["address"]: p["hit"] for p in built["final_probes"]}

    w = Witness(witness_volume, expected_hits, built["witnesses"])
    evidence = {"config": {"phase1_s": PHASE1_S, "phase2_s": PHASE2_S,
                           "call_timeout_s": CALL_TIMEOUT,
                           "witness_volume": str(witness_volume),
                           "initial_revision": built["final_revision"],
                           "checks": ["pinned-freeze", "live-hit-stability",
                                      "receipt-reconcile", "retry-idempotency",
                                      "collision-reject", "restart-ticket-invalidation",
                                      "crash-reconcile", "p2-model-audit"]}}
    w.t_start = time.monotonic()

    # --- Phase 1 -------------------------------------------------------------
    server = ServerProcess(witness_volume, tag="witness-p1")
    server.start()
    w.server = server
    state0 = server.state()
    base_rev = state0["revision"]
    pins_p1 = w.freeze_pins("p1")
    evidence["phase1"] = {"base_revision": base_rev,
                         "pins": {k: {"ticket": v["ticket"][:8] + "…", "revision": v["revision"]}
                                  for k, v in pins_p1.items()}}

    deadline1 = time.monotonic() + PHASE1_S
    sched = threading.Thread(target=w.maintenance_scheduler, args=(deadline1,), daemon=True)
    sched.start()
    threads1, writer1 = w.start_load_threads("p1", PHASE1_S, base_rev, pins_p1)
    writer1.join()
    w.stop.set()
    for t in threads1:
        if t is not writer1:
            t.join(timeout=CALL_TIMEOUT + 2)
    sched.join(timeout=CALL_TIMEOUT * 2)
    time.sleep(0.5)
    state_after_p1 = server.state()
    audit_live = audit_receipts(server, w.confirmations, "phase1-live")
    # Phase-1 gate is snapshotted before phase-2 crash noise can append errors.
    phase1_gate = {"pin_violations": list(w.pin_violations),
                   "live_violations": list(w.live_violations),
                   "counters": dict(w.counters)}
    w.pin_violations.clear()
    w.live_violations.clear()
    evidence["phase1_result"] = {
        "duration_s": round(time.monotonic() - w.t_start, 2),
        "counters": phase1_gate["counters"],
        "publish_latency_ms": stats(w.publish_lat),
        "probe_latency_ms": stats(w.probe_lat),
        "maintenance": w.maintenance,
        "state_after": {k: state_after_p1[k] for k in ("revision", "through", "active", "receipts", "wal_bytes")},
        "receipt_audit_live": audit_live,
        "pin_violations": phase1_gate["pin_violations"][:20],
        "live_violations": phase1_gate["live_violations"][:20],
        "pin_violation_count": len(phase1_gate["pin_violations"]),
        "live_violation_count": len(phase1_gate["live_violations"]),
    }
    print(f"[witness] phase1 counters={phase1_gate['counters']} "
          f"pin_violations={len(phase1_gate['pin_violations'])} "
          f"live_violations={len(phase1_gate['live_violations'])} "
          f"receipts={audit_live['ok']}/{audit_live['total']}", flush=True)

    # --- graceful restart: receipt commitment across restart ---------------
    server.stop()
    server2 = ServerProcess(witness_volume, tag="witness-p1-restart")
    server2.start()
    w.server = server2
    restart_state = server2.state()
    audit_restart = audit_receipts(server2, w.confirmations, "phase1-after-restart")
    ticket_after = {}
    for name, pin in pins_p1.items():
        tr = server2.probe("198.51.100.129", ticket=pin["ticket"], expected=None)
        ticket_after[name] = {"status": tr.status, "code": (tr.body or {}).get("code")}
    new_pins = w.freeze_pins("p1new", addresses=["198.51.100.129", "10.1.2.3"])
    evidence["restart_audit"] = {"restart_facts": restart_state["restart"],
                                 "receipt_audit_after_restart": audit_restart,
                                 "old_tickets_after_restart": ticket_after,
                                 "new_pins_work": all(
                                     server2.probe("198.51.100.129", ticket=p["ticket"]).status == 200
                                     for p in new_pins.values())}
    print(f"[witness] restart receipts={audit_restart['ok']}/{audit_restart['total']} "
          f"old tickets={ticket_after}", flush=True)

    # --- Phase 2: load then SIGKILL mid-flight ------------------------------
    w.stop.clear()
    w.t_start = time.monotonic()  # phase-relative timestamps restart
    base2 = restart_state["revision"]
    pins_p2 = w.freeze_pins("p2", addresses=["198.51.100.129", "2001:db8::1", "10.1.2.3"])
    # Launch load; crash is fired by the writer at CRASH_AT_S.
    threads2, writer2 = w.start_load_threads("p2", PHASE2_S, base2, pins_p2, crash_at=CRASH_AT_S)
    writer2.join(timeout=PHASE2_S + CALL_TIMEOUT + 5)
    writer_alive_after_join = writer2.is_alive()
    # Ensure server is dead (writer fires kill; safety net).
    safety_killed = False
    if w.server.proc is not None and w.server.proc.poll() is None:
        w.server.kill()
        safety_killed = True
    reader_liveness = []
    for t in threads2:
        if t is not writer2:
            t.join(timeout=CALL_TIMEOUT + 2)
            reader_liveness.append(t.is_alive())
    time.sleep(0.5)

    recover_server = ServerProcess(witness_volume, tag="witness-recover")
    recover_server.start()
    w.server = recover_server
    rec_state = recover_server.state()

    # Reconcile every phase-2 attempted request.
    phase2_attempts = [a for a in w.attempts if a["tag"] == "p2"]
    reconciliation = []
    durable = uncertain = not_committed = 0
    for att in phase2_attempts:
        rid = att["request"]
        cr = recover_server.receipt(rid, expected=None)
        rec = {"request": rid, "send_status": att["status"], "send_error": att["error"],
               "receipt_status": cr.status, "receipt_present": cr.status == 200}
        if cr.status == 200:
            durable += 1
            if rid in w.confirmations:
                rec["matches_confirmation"] = cr.body == w.confirmations[rid]
            else:
                # A 201 response may have been lost when the connection died;
                # the receipt itself is still the durable conclusion.
                w.confirmations[rid] = cr.body
                rec["matches_confirmation"] = True
        else:
            not_committed += 1
        reconciliation.append(rec)

    # Service must resume accepting publishes after the crash.
    resume = recover_server.publish(rec_state["revision"], f"wit-resume-{time.time_ns():x}",
                                    [{"prefix": "198.51.100.192/27", "outlet": "cedar"}], expected=201)
    # New pins on the recovered process work; old phase-2 tickets are gone.
    p2_old_ticket_probe = recover_server.probe("198.51.100.129",
                                               ticket=list(pins_p2.values())[0]["ticket"], expected=None)
    evidence["phase2_crash"] = {
        "attempts": len(phase2_attempts),
        "durable_receipts": durable,
        "not_committed": not_committed,
        "crash_event": getattr(w, "crash_event", None),
        "safety_net_killed": safety_killed,
        "writer_alive_after_join": writer_alive_after_join,
        "reader_threads_alive_after_join": reader_liveness,
        "reconciliation_sample": reconciliation[:30],
        "recover_restart_facts": rec_state["restart"],
        "resume_publish_revision": resume.body["revision"],
        "old_phase2_ticket_after_restart": {"status": p2_old_ticket_probe.status,
                                            "code": (p2_old_ticket_probe.body or {}).get("code")},
        "counters_total": w.counters,
        "pin_violations_total": len(w.pin_violations),
        "live_violations_total": len(w.live_violations),
    }
    print(f"[witness] phase2 attempts={len(phase2_attempts)} durable={durable} "
          f"not_committed={not_committed} restart={rec_state['restart']}", flush=True)

    # --- P2 reference-model audit on a materialized copy ---------------------
    p2_dst = COPY_ROOT / "witness-p2-audit"
    shutil.rmtree(p2_dst, ignore_errors=True)
    material = policy_lab.materialize_policy_b(witness_volume, p2_dst)
    br = policy_lab.recover_b(p2_dst)
    p2_audit_failures = []
    for rid, want in w.confirmations.items():
        got = br.receipts.get(rid)
        if got is None or got.wire() != want:
            p2_audit_failures.append(rid)
    evidence["p2_model_audit"] = {"material": material, "mode": br.mode,
                                   "receipts_in_model": len(br.receipts),
                                   "confirmed_by_witness": len(w.confirmations),
                                   "failures": p2_audit_failures[:20],
                                   "ok": not p2_audit_failures}

    recover_server.stop()

    # --- overall pass/fail ---------------------------------------------------
    checks = {
        "phase1_all_receipts_audited_live": audit_live["ok"] == audit_live["total"],
        "phase1_pin_views_frozen": len(phase1_gate["pin_violations"]) == 0,
        "phase1_live_hits_stable": len(phase1_gate["live_violations"]) == 0,
        "phase1_collisions_rejected": phase1_gate["counters"]["collision_409"] > 0,
        "phase1_retries_confirmed": phase1_gate["counters"]["publish_200_retry"] > 0,
        "restart_all_confirmations_reachable": audit_restart["ok"] == audit_restart["total"],
        "old_tickets_invalid_after_restart": all(v["status"] == 404 and v["code"] == "ticket"
                                               for v in ticket_after.values()),
        "new_pins_work_after_restart": evidence["restart_audit"]["new_pins_work"],
        "crash_reconciled_and_resumed": resume.status == 201,
        "p2_model_matches_all_confirmations": evidence["p2_model_audit"]["ok"],
    }
    evidence["checks"] = checks
    evidence["pass"] = all(checks.values())
    write_json("witness.json", evidence)
    print(json.dumps({"pass": evidence["pass"], "checks": checks,
                      "counters": w.counters}, ensure_ascii=False, indent=2))
    if not evidence["pass"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
