"""Fault and retention-policy impact matrix.

Exercises, on isolated COPIES of real volumes:
  * historical receipt reachability under P1 (shipped app) and P2 (reference
    anchored-retention model);
  * same-request/different-content rejection after restart and under P2;
  * one complete but checksum-bad frame at early / boundary / suffix positions
    under P1 (real process must refuse start, exit 2) and under P2 (receipt
    index corruption + anchored suffix corruption);
  * incomplete trailing header cleanup (positive tail rule);
  * crash (SIGKILL) during checkpoint races plus deterministic crash-window
    states (temp file left, segment renamed but manifest not installed,
    compact manifest installed but old segments not collected);
  * P2 reclaim crash states (legacy full-WAL + index merge, partial rotation
    tail) and the fact that the shipped app cannot read an anchored layout
    without the policy change.

All artifacts stay under CEDAR_LAB_ROOT/copies and are discarded per drill;
the golden comparison volumes are never mutated.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import time
from pathlib import Path

from cedarlab import (
    COPY_ROOT, LAB_ROOT, ServerProcess, frame_spans, run_subprocess_expect_exit,
    write_json,
)
from cedarfib.frames import HEADER as CF_HEADER, MAGIC as CF_MAGIC
from cedarfib.encoding import encode
from cedarfib.frames import pack
from cedarfib.manifest import load as load_manifest
from cedarfib.prefix import parse_prefix
from cedarfib.rules import Version
from cedarfib import segments as segments_mod
import policy_lab

MATRIX: list[dict] = []


def record(drill_id: str, title: str, policy: str, passed: bool, **evidence):
    item = {"id": drill_id, "title": title, "policy": policy,
            "passed": bool(passed), "evidence": evidence}
    MATRIX.append(item)
    print(f"[{'PASS' if passed else 'FAIL'}] {drill_id} {title}", flush=True)
    if not passed:
        print("   evidence:", json.dumps(evidence, ensure_ascii=False)[:800], flush=True)
    return item


def fresh_copy(src: Path, name: str) -> Path:
    dst = COPY_ROOT / name
    if dst.exists():
        shutil.rmtree(dst)
    return shutil.copytree(src, dst)


def flip_body_byte(path: Path, revision: int | None = None, seq: int | None = None,
                   body_offset: int = 5, magic: bytes | None = None) -> dict:
    data = bytearray(path.read_bytes())
    target = None
    for offset, end, mg, size, rev, crc in frame_spans(bytes(data)):
        if magic is not None and mg != magic:
            continue
        if revision is not None and rev == revision:
            target = (offset, size)
            break
        if seq is not None and rev == seq:  # receipt index reuses the header seq field
            target = (offset, size)
            break
    if target is None:
        raise RuntimeError(f"frame not found in {path} rev={revision} seq={seq} magic={magic}")
    offset, size = target
    body_start = offset + CF_HEADER.size
    idx = body_start + min(body_offset, max(0, size - 1))
    original = data[idx]
    data[idx] ^= 0xFF
    path.write_bytes(bytes(data))
    return {"path": str(path), "frame_offset": offset, "body_size": size,
            "byte_index": idx, "original_byte": original, "flipped_to": data[idx]}


def real_start_expect_reject(volume: Path, needle: str) -> dict:
    proc = run_subprocess_expect_exit(volume, timeout_s=40)
    stderr = proc.stderr or ""
    stdout = proc.stdout or ""
    ok = proc.returncode == 2 and needle in stderr and not stdout.startswith("杉径 ")
    return {"returncode": proc.returncode, "stderr_tail": stderr[-600:],
            "stdout_tail": stdout[-200:], "needle": needle, "rejected_as_expected": ok}


# ---------------------------------------------------------------------------
# Scenario volume: 63 generations, checkpoint boundary at 61, two suffix frames
# ---------------------------------------------------------------------------

SCENARIO = LAB_ROOT / "scenario"


def build_scenario() -> dict:
    if SCENARIO.exists():
        shutil.rmtree(SCENARIO)
    SCENARIO.mkdir(parents=True)
    cover = [{"prefix": p, "outlet": o} for p, o in [
        ("0.0.0.0/0", "core4"), ("::/0", "core6"),
        ("198.51.100.0/24", "amber"), ("198.51.100.128/25", "flint"),
        ("198.51.100.192/27", "cedar"), ("2001:db8:0:1::1/128", "cedar6")]]
    server = ServerProcess(SCENARIO, tag="fault-scenario")
    server.start()
    meta = {"special": {}, "prefix_rev": {}}
    try:
        seed_payload = {"base": 0, "request": "fm-early-0001", "changes": cover}
        r = server.call("publish", seed_payload, expected=201)
        assert r.body["revision"] == 1
        meta["special"]["early"] = {"request": "fm-early-0001", "revision": 1, "payload": seed_payload}

        rev = 1
        for i in range(1, 61):
            req = f"fm-cover-{i:04d}"
            payload = {"base": rev, "request": req, "changes": cover}
            r = server.call("publish", payload, expected=201)
            rev = r.body["revision"]
            if i == 30:
                meta["special"]["boundary31"] = {"request": req, "revision": rev, "payload": payload}
            if i == 60:
                meta["special"]["covered61"] = {"request": req, "revision": rev, "payload": payload}
            if i == 30:
                server.maintain("checkpoint")
        server.maintain("checkpoint")
        compact = server.maintain("compact")
        meta["compact_job"] = compact

        for req, base, change in [
            ("fm-suffix-a", 61, {"prefix": "198.51.100.192/27", "outlet": "cedar"}),
            ("fm-suffix-b", 62, {"prefix": "10.0.0.0/8", "outlet": "oak"}),
        ]:
            r = server.publish(base, req, [change], expected=201)
            meta["special"][req] = {"request": req, "revision": r.body["revision"],
                                    "payload": {"base": base, "request": req, "changes": [change]}}
        meta["final_revision"] = rev + 2

        retry = server.call("publish", seed_payload, expected=200)
        meta["seed_retry"] = {"repeated": retry.body.get("repeated"),
                              "revision": retry.body.get("revision")}
        collision = server.call("publish",
                                {"base": 63, "request": "fm-early-0001",
                                 "changes": [{"prefix": "198.51.100.128/25", "outlet": "amber"}]},
                                expected=409)
        meta["seed_collision"] = {"code": collision.body.get("code"),
                                  "revision": collision.body.get("revision")}
        b30 = meta["special"]["boundary31"]["payload"]
        mid_retry = server.call("publish", b30, expected=200)
        meta["boundary_retry"] = {"repeated": mid_retry.body.get("repeated"),
                                  "revision": mid_retry.body.get("revision")}
        state = server.state()
        meta["state"] = {k: state[k] for k in ("revision", "through", "active", "receipts", "wal_bytes")}
        meta["restart"] = state["restart"]
    finally:
        server.stop()
    write_json("fault-scenario-meta.json", meta)
    return meta


# ---------------------------------------------------------------------------
# Crash-checkpoint race base: 4096 distinct active prefixes (16 x 256 batch)
# ---------------------------------------------------------------------------

CRASH_BASE = LAB_ROOT / "crashbase"


def build_crash_base() -> dict:
    if CRASH_BASE.exists():
        shutil.rmtree(CRASH_BASE)
    CRASH_BASE.mkdir(parents=True)
    prefixes = [f"10.{a}.{b}.0/24" for a in range(16) for b in range(256)]  # 4096
    assert len(prefixes) == 4096
    server = ServerProcess(CRASH_BASE, tag="fault-crashbase")
    server.start()
    prefix_rev: dict[str, int] = {}
    try:
        rev = 0
        for batch in range(16):
            chunk = prefixes[batch * 256:(batch + 1) * 256]
            changes = [{"prefix": p, "outlet": "oak"} for p in chunk]
            req = f"crash-batch-{batch + 1:02d}"
            r = server.publish(rev, req, changes, expected=201)
            rev = r.body["revision"]
            for p in chunk:
                prefix_rev[p] = rev
        state = server.state()
        meta = {"prefixes": prefixes, "prefix_rev": prefix_rev, "revision": rev,
                "receipts": state["receipts"], "wal_bytes": state["wal_bytes"]}
    finally:
        server.stop()
    write_json("fault-crashbase-meta.json", {k: v for k, v in meta.items() if k != "prefix_rev"}
               | {"prefix_rev_count": len(prefix_rev)})
    return meta


def build_compact_base() -> Path:
    root = LAB_ROOT / "compactbase"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    cover = [{"prefix": p, "outlet": o} for p, o in [
        ("198.51.100.0/24", "amber"), ("198.51.100.128/25", "flint"),
        ("198.51.100.192/27", "cedar"), ("2001:db8::/32", "spruce")]]
    server = ServerProcess(root, tag="fault-compactbase")
    server.start()
    try:
        server.call("publish", {"base": 0, "request": "cb-seed", "changes": cover}, expected=201)
        rev = 1
        for i in range(1, 49):
            r = server.publish(rev, f"cb-cover-{i:04d}", cover, expected=201)
            rev = r.body["revision"]
            if i == 24:
                server.maintain("checkpoint")
        server.maintain("checkpoint")  # second layer through 49
        state = server.state()
        assert len(state["layers"]) == 2, state["layers"]
    finally:
        server.stop()
    return root


# ---------------------------------------------------------------------------
# Drill phases
# ---------------------------------------------------------------------------

def drill_receipts_and_collision(scenario_meta: dict):
    # F01: P1 live reachability after cold restart on a copy
    dst = fresh_copy(SCENARIO, "f01-p1-receipts")
    server = ServerProcess(dst, tag="f01-p1")
    observed = {}
    try:
        server.start()
        state = server.state()
        observed["restart"] = state["restart"]
        checks = {}
        expected = policy_lab.p1_recovery_snapshot(dst)[1].receipts
        for key in ("early", "boundary31", "covered61", "fm-suffix-a", "fm-suffix-b"):
            spec = scenario_meta["special"][key]
            rid = spec["request"]
            cr = server.receipt(rid)
            want = expected[rid].wire()
            checks[key] = {"request": rid, "status": cr.status,
                           "ok": cr.status == 200 and cr.body == want,
                           "revision": cr.body.get("revision")}
        retry = server.call("publish", scenario_meta["special"]["early"]["payload"], expected=200)
        collision = server.call("publish",
                                {"base": 63, "request": "fm-early-0001",
                                 "changes": [{"prefix": "198.51.100.128/25", "outlet": "amber"}]},
                                expected=409)
        probe = server.probe("198.51.100.129")
        observed["checks"] = checks
        observed["seed_retry"] = {"repeated": retry.body.get("repeated"),
                                  "revision": retry.body.get("revision")}
        observed["collision"] = {"code": collision.body.get("code"),
                                 "revision": collision.body.get("revision")}
        observed["probe_flint"] = probe.body["match"]
        passed = (all(c["ok"] for c in checks.values())
                  and observed["seed_retry"]["repeated"] is True
                  and observed["collision"]["code"] == "request-reused"
                  and observed["probe_flint"]["outlet"] == "flint"
                  and state["restart"]["replayed"] == 2
                  and state["restart"]["discarded_bytes"] == 0)
    finally:
        server.stop()
    record("F01", "P1 冷重启后全部历史回执可达（含已刷边界与后缀）", "A 全量WAL", passed, **observed)

    # F02: P2 reference model on a materialized copy
    dst2 = COPY_ROOT / "f02-p2-receipts"
    material = policy_lab.materialize_policy_b(SCENARIO, dst2)
    t0 = time.perf_counter()
    br = policy_lab.recover_b(dst2)
    p2_ms = (time.perf_counter() - t0) * 1000
    p1_receipts = policy_lab.p1_recovery_snapshot(SCENARIO)[1].receipts
    special_ok = {}
    for key in ("early", "boundary31", "covered61", "fm-suffix-a", "fm-suffix-b"):
        rid = scenario_meta["special"][key]["request"]
        got = br.receipts.get(rid)
        special_ok[key] = {"present": got is not None,
                           "matches_p1": got == p1_receipts[rid] if got else False,
                           "revision": got.revision if got else None}
    passed = (material["mode"] == "anchored" and br.mode == "anchored"
              and br.state_frames == 2 and br.replayed == 2
              and len(br.receipts) == 63 and br.receipts == p1_receipts
              and all(v["matches_p1"] for v in special_ok.values()))
    record("F02", "P2 锚定回收+回执索引：历史/边界/后缀回执与 P1 完全一致", "B 锚定+回执索引",
           passed, material=material, recover_b_ms=round(p2_ms, 3),
           mode=br.mode, state_frames=br.state_frames, replayed=br.replayed,
           receipt_count=len(br.receipts), special=special_ok)

    # F03: shipped app cannot read the anchored layout (policy requires code)
    reject = real_start_expect_reject(dst2, "invalid journal header at byte 0")
    record("F03", "现状应用直接打开 P2 锚定 WAL 会拒启（政策 B 需应用改造，本任务不改应用）",
           "A 应用 / B 布局", reject["rejected_as_expected"], **reject)
    return dst2


def drill_corruption(scenario_meta: dict, p2_dir: Path):
    # F04-F06: complete bad frame under P1 at three positions
    positions = [("F04", "早期第1帧（rev1，已被段覆盖）", 1, "invalid journal checksum at revision 1"),
                 ("F05", "刷段边界帧（rev31）", 31, "invalid journal checksum at revision 31"),
                 ("F06", "刷段后后缀帧（rev62）", 62, "invalid journal checksum at revision 62")]
    for drill_id, title, rev, needle in positions:
        dst = fresh_copy(SCENARIO, f"{drill_id}-corrupt-rev{rev}")
        flip = flip_body_byte(dst / "cedar.wal", revision=rev)
        reject = real_start_expect_reject(dst, needle)
        record(drill_id, f"完整损坏帧·{title}：P1 严格拒启，不按半帧清理", "A 全量WAL",
               reject["rejected_as_expected"], flip=flip, **reject)

    # F07: complete bad receipt-index frame under P2
    dst = COPY_ROOT / "F07-p2-bad-receipt"
    shutil.rmtree(dst, ignore_errors=True)
    policy_lab.materialize_policy_b(SCENARIO, dst)
    flip = flip_body_byte(dst / "cedar.receipts", seq=1)
    try:
        policy_lab.recover_b(dst)
        raised = None
    except policy_lab.PolicyFault as exc:
        raised = str(exc)
    passed = raised is not None and "receipt-index checksum at seq 1" in raised
    record("F07", "P2 回执索引完整坏帧：严格拒绝恢复（与 WAL 同等级校验）", "B 锚定+回执索引",
           passed, flip=flip, error=raised)

    # F08: complete bad suffix frame inside anchored P2 WAL
    dst = COPY_ROOT / "F08-p2-bad-suffix"
    shutil.rmtree(dst, ignore_errors=True)
    policy_lab.materialize_policy_b(SCENARIO, dst)
    flip = flip_body_byte(dst / "cedar.wal", revision=62)
    try:
        policy_lab.recover_b(dst)
        raised = None
    except policy_lab.PolicyFault as exc:
        raised = str(exc)
    passed = raised is not None and "invalid WAL checksum at revision 62" in raised
    record("F08", "P2 锚定 WAL 后缀完整坏帧：严格拒恢复", "B 锚定+回执索引",
           passed, flip=flip, error=raised)


def drill_tail_and_collision_after(scenario_meta: dict):
    # F09: incomplete final header -> trim and serve
    dst = fresh_copy(SCENARIO, "F09-tail")
    with (dst / "cedar.wal").open("ab") as fh:
        fh.write(b"CFW1\x00\x00")  # 6 bytes of an incomplete 20-byte header
    server = ServerProcess(dst, tag="f09-tail")
    observed = {}
    try:
        server.start()
        state = server.state()
        observed["restart"] = state["restart"]
        receipt = server.receipt("fm-early-0001")
        probe = server.probe("198.51.100.129")
        pub = server.publish(63, "fm-tail-after-trim",
                              [{"prefix": "198.51.100.192/27", "outlet": "cedar"}], expected=201)
        observed["early_receipt_ok"] = receipt.status == 200 and receipt.body["revision"] == 1
        observed["probe"] = probe.body["match"]
        observed["new_publish_revision"] = pub.body["revision"]
        passed = (state["restart"]["discarded_bytes"] == 6
                  and state["restart"]["replayed"] == 2
                  and observed["early_receipt_ok"]
                  and probe.body["match"]["outlet"] == "flint"
                  and pub.body["revision"] == 64)
    finally:
        server.stop()
    record("F09", "末尾不足一帧（6 字节坏头）：清理后完整回执与转发保留，可继续发布", "A 全量WAL",
           passed, **observed)


def drill_checkpoint_kill_races(crash_meta: dict):
    delays = [0.0, 0.002, 0.005, 0.01, 0.02, 0.03, 0.05, 0.08]
    attempts = []
    for k, delay in enumerate(delays, start=1):
        dst = fresh_copy(CRASH_BASE, f"F10-kill-{k}")
        server = ServerProcess(dst, tag=f"f10-kill-{k}")
        attempt = {"attempt": k, "kill_delay_s": delay}
        try:
            server.start()
            state0 = server.state()
            attempt["revision_before"] = state0["revision"]
            job = server.call("maintain", {"action": "checkpoint"}, expected=202).body["job"]
            attempt["job"] = job
            if delay:
                time.sleep(delay)
            server.kill()
            attempt["killed"] = True
        except Exception as exc:  # noqa: BLE001
            attempt["start_error"] = repr(exc)
            server.kill()
        # Inspect the on-disk crash state without any live owner.
        try:
            manifest = load_manifest(dst)
            layer_files = sorted(p.name for p in dst.glob("layer-*.run"))
            temp_files = sorted(p.name for p in dst.glob(".cedar-*"))
            attempt["manifest_through"] = manifest.through
            attempt["manifest_runs"] = len(manifest.runs)
            attempt["layer_files_on_disk"] = layer_files
            attempt["temp_files"] = temp_files
            if manifest.through == crash_meta["revision"] and manifest.runs:
                attempt["crash_state"] = "checkpoint-installed"
            elif layer_files and manifest.through == 0:
                attempt["crash_state"] = "segment-renamed-manifest-old"
            elif temp_files:
                attempt["crash_state"] = "temp-write-left"
            else:
                attempt["crash_state"] = "before-segment-or-clean"
        except Exception as exc:  # noqa: BLE001
            attempt["inspect_error"] = repr(exc)

        # Restart the survivor copy through the real app and verify.
        restart = ServerProcess(dst, tag=f"f10-recover-{k}")
        try:
            restart.start()
            state = restart.state()
            attempt["restart_facts"] = state["restart"]
            attempt["restart_revision"] = state["revision"]
            attempt["receipts"] = state["receipts"]
            probes = []
            for addr, prefix in [("10.3.7.5", "10.3.7.0/24"), ("10.15.250.9", "10.15.250.0/24"),
                                 ("10.0.0.1", "10.0.0.0/24"), ("10.7.200.200", "10.7.200.0/24")]:
                pr = restart.probe(addr)
                probes.append({"address": addr, "expected_prefix": prefix,
                               "hit": pr.body.get("match") and [pr.body["match"]["prefix"],
                                                                 pr.body["match"]["outlet"]],
                               "ok": bool(pr.body.get("match") and pr.body["match"]["prefix"] == prefix
                                          and pr.body["match"]["outlet"] == "oak")})
            pub = restart.publish(crash_meta["revision"], f"f10-after-crash-{k}",
                                  [{"prefix": "10.99.99.0/24", "outlet": "oak"}], expected=201)
            attempt["probes"] = probes
            attempt["publish_after_recovery_rev"] = pub.body["revision"]
            attempt["recovered_ok"] = (
                state["revision"] == crash_meta["revision"]
                and state["receipts"] == crash_meta["receipts"]
                and all(p["ok"] for p in probes)
                and pub.status == 201)
        except Exception as exc:  # noqa: BLE001
            attempt["recovery_error"] = repr(exc)
            attempt["recovered_ok"] = False
        finally:
            restart.stop()
        attempts.append(attempt)
        print(f"[F10] attempt {k}: delay={delay}s state={attempt.get('crash_state')} "
              f"restart_ok={attempt.get('recovered_ok')} orphans={attempt.get('restart_facts',{}).get('orphan_runs')}",
              flush=True)
    passed = all(a.get("recovered_ok") for a in attempts)
    record("F10", "刷段作业中 SIGKILL 竞态 8 次：任一崩溃点后重启均恢复代次/回执/命中并可发布",
           "A 全量WAL + 段协议", passed, attempts=attempts,
           crash_states_seen=sorted({a.get("crash_state") for a in attempts}))


def drill_deterministic_crash_states(crash_meta: dict, compact_root: Path):
    # F11a: stale temp file from a killed atomic segment write
    dst = fresh_copy(CRASH_BASE, "F11a-temp")
    (dst / ".cedar-leftover-temp").write_bytes(b"partial-segment-bytes")
    server = ServerProcess(dst, tag="f11a")
    try:
        server.start()
        state = server.state()
        temp_after = [p.name for p in dst.glob(".cedar-*")]
        pub = server.publish(crash_meta["revision"], "f11a-pub",
                             [{"prefix": "10.98.98.0/24", "outlet": "oak"}], expected=201)
        ok = state["revision"] == crash_meta["revision"] and pub.status == 201 and bool(temp_after)
    finally:
        server.stop()
    record("F11a", "确定性崩溃点·段临时文件残留：不参与引用，重启正常接单（临时文件不自动回收，运维需知晓）",
           "A 段原子写", ok, restart=state["restart"], temp_files_after=temp_after)

    # F11b: segment renamed+fsynced but manifest not installed
    dst = fresh_copy(CRASH_BASE, "F11b-renamed")
    prefix_versions = {}
    for p in crash_meta["prefixes"]:
        prefix_versions[parse_prefix(p)] = Version(crash_meta["prefix_rev"][p], "oak")
    seg = segments_mod.write(dst, prefix_versions, crash_meta["revision"])
    layer_before = [p.name for p in dst.glob("layer-*.run")]
    server = ServerProcess(dst, tag="f11b")
    try:
        server.start()
        state = server.state()
        layer_after = [p.name for p in dst.glob("layer-*.run")]
        pr = server.probe("10.10.10.10")
        ok = (state["revision"] == crash_meta["revision"]
              and state["restart"]["orphan_runs"] >= 1
              and pr.body["match"]["prefix"] == "10.10.10.0/24"
              and seg.ref.name not in layer_after)
    finally:
        server.stop()
    record("F11b", "确定性崩溃点·段已改名但清单未安装：重启按 WAL 重建活动层并清理未引用段",
           "A 清单+收集", ok, new_layer=seg.ref.name, layers_before=layer_before,
           layers_after=layer_after, restart=state["restart"], probe=pr.body["match"])

    # F11c: compact manifest installed but old segments not yet collected
    dst = fresh_copy(compact_root, "F11c-compact")
    manifest = load_manifest(dst)
    # Load both referenced layers with after-boundary 0, exactly as recovery does.
    layers = [segments_mod.load(dst, ref, 0) for ref in manifest.runs]
    plan = __import__("cedarfib.maintenance", fromlist=["Plan"]).Plan(
        action="compact", through=manifest.through, active={}, layers=tuple(layers))
    new_seg = __import__("cedarfib.maintenance", fromlist=["compact"]).compact(dst, plan)
    installed = manifest.install(dst, new_seg.ref.through, (new_seg.ref,))
    old_files_before_collect = sorted(p.name for p in dst.glob("layer-*.run"))
    server = ServerProcess(dst, tag="f11c")
    try:
        server.start()
        state = server.state()
        files_after = sorted(p.name for p in dst.glob("layer-*.run"))
        receipt = server.receipt("cb-seed")
        probe = server.probe("198.51.100.129")
        ok = (state["restart"]["orphan_runs"] == 2
              and len(state["layers"]) == 1
              and receipt.status == 200 and receipt.body["revision"] == 1
              and probe.body["match"]["outlet"] == "flint"
              and len(files_after) == 1)
    finally:
        server.stop()
    record("F11c", "确定性崩溃点·压实清单已安装、旧段未收集：下次启动收集 2 个旧段，票/回执/命中不变",
           "A 压实协议", ok, old_files_before_collect=old_files_before_collect,
           files_after=files_after, restart=state["restart"],
           receipt_revision=receipt.body.get("revision"), probe=probe.body["match"])


def drill_p2_crash_states(scenario_meta: dict, p2_dir: Path):
    # F12a: crash after receipt index durable but before WAL reclaim -> legacy merge
    dst = COPY_ROOT / "F12a-p2-legacy-merge"
    material = policy_lab.materialize_policy_b(SCENARIO, dst, keep_full_wal_as_legacy=True)
    br = policy_lab.recover_b(dst)
    p1_receipts = policy_lab.p1_recovery_snapshot(SCENARIO)[1].receipts
    ok = (br.mode == "legacy" and br.receipts == p1_receipts
          and br.state_frames == 63 and br.replayed == 2)
    record("F12a", "P2 崩溃点·回执索引已持久化而 WAL 尚未回收：旧全量链+索引合并恢复，结论不丢",
           "B 锚定+回执索引", ok, material=material, mode=br.mode,
           state_frames=br.state_frames, replayed=br.replayed, receipts=len(br.receipts))

    # F12b: partial rotated tail (what an unsafe in-place rotation could leave)
    dst = COPY_ROOT / "F12b-p2-partial"
    shutil.rmtree(dst, ignore_errors=True)
    policy_lab.materialize_policy_b(SCENARIO, dst)
    wal = dst / "cedar.wal"
    data = wal.read_bytes()
    anchor_len = CF_HEADER.size  # anchor header with size 0
    wal.write_bytes(data[:anchor_len + 10])  # 10 bytes of the first suffix header
    br = policy_lab.recover_b(dst)
    ok = br.mode == "anchored" and br.state_frames == 0 and br.tail_dropped_bytes == 10
    record("F12b", "P2 旋转若留下半截后缀：参考模型只认完整帧并报告 10 字节尾；正式协议须用原子改名避免此态",
           "B 旋转协议约束", ok, mode=br.mode, state_frames=br.state_frames,
           tail_dropped_bytes=br.tail_dropped_bytes, wal_bytes=wal.stat().st_size)


def main():
    scenario_meta = build_scenario()
    crash_meta = build_crash_base()
    compact_root = build_compact_base()

    p2_dir = drill_receipts_and_collision(scenario_meta)
    drill_corruption(scenario_meta, p2_dir)
    drill_tail_and_collision_after(scenario_meta)
    drill_checkpoint_kill_races(crash_meta)
    drill_deterministic_crash_states(crash_meta, compact_root)
    drill_p2_crash_states(scenario_meta, p2_dir)

    summary = {
        "total": len(MATRIX),
        "passed": sum(1 for item in MATRIX if item["passed"]),
        "failed": [item["id"] for item in MATRIX if not item["passed"]],
        "drills": MATRIX,
    }
    write_json("fault-matrix.json", summary)
    print(json.dumps({"total": summary["total"], "passed": summary["passed"],
                      "failed": summary["failed"]}, ensure_ascii=False, indent=2))
    if summary["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
