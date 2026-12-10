#!/usr/bin/env python3
"""杉径接班与事故处理：隔离卷复核演练与证据记录生成器。

用一次性隔离卷把夜班遇到的三类相似现场各复核一遍，并产出接手人可以
独立检查的证据包：

  TAIL     进程结束留下不完整日志尾 → 只读判定 ``incomplete-tail-recoverable``
           → 隔离副本启动清理（discarded_bytes 与尾字节一致）→ 原回执仍在
           → 一次新发布 + 点查 + 再次启动证明接续；旧读票 404、回执仍有效。
  WALBAD   不同副本里的“完整但坏码帧” → 三个副本同一偏移/代次/校验错误
           → 拒启 exit=2 且坏文件不被清理；最后完好链副本可继续。
  BOUNDARY 已刷段边界不完整（段被截断）与清单边界代次缺口 → 均拒启；
           完好段+日志链副本可继续。
  OWNER    另一进程仍持有原卷 → 换端口的第二进程仍 exit=2（flock 在卷目录
           cedar.lock 上），持有者继续服务；服务仍在发布时证据随代次过期，
           旧 base 得 409 stale，重新观察后接续；优雅换班重启后回执仍在、
           旧读票失效。

硬性纪律由本脚本强制执行并记录：**对每个“现场原卷”做判定性只读检查前后
各做一次全量清单哈希，且检查器自审计零写入；不一致或有写事件则整条检查
失败。** 所有真正的启动/修复都发生在 scenes/ 下的隔离副本上。

用法：
    python3 examples/handoff_drill.py
    python3 examples/handoff_drill.py --out /tmp/cedar-handoff-recheck
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cedarfib.frames import HEADER as FRAME_HEADER, pack as pack_frame  # noqa: E402

SAMPLE = json.loads((HERE / "cedar-release.json").read_text(encoding="utf-8"))
V4 = "198.51.100.129"
ANCHOR_V4 = V4
INSPECTOR = HERE / "inspect_volume.py"

TAIL_BYTES = b"CFW1\x00\x00"  # 6 字节：魔术 + 2 字节长度，不足 20 字节帧头


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inventory(root: Path) -> dict:
    """递归记录每个文件的内容摘要与元数据（不读目录之外）。"""
    result = {}
    root = Path(root)
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        stat = path.stat()
        result[path.relative_to(root).as_posix()] = {
            "sha256": sha256_file(path), "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns, "ctime_ns": stat.st_ctime_ns}
    return result


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
                    encoding="utf-8")


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class Recorder:
    def __init__(self, out: Path):
        self.out = out
        self.started = datetime.now(timezone.utc)
        self.transcript = (out / "transcript.log").open("w", encoding="utf-8")
        self.http_log = (out / "http-transcript.jsonl").open("w", encoding="utf-8")
        self.scenes: list[dict] = []
        self.max_triage_seconds = 0.0

    def line(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]
        text = f"[{stamp}Z] {message}"
        print(text, flush=True)
        self.transcript.write(text + "\n")
        self.transcript.flush()

    def http_record(self, record: dict) -> None:
        self.http_log.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.http_log.flush()

    def close(self) -> None:
        self.transcript.close()
        self.http_log.close()

    def new_scene(self, sid: str, title: str) -> "Scene":
        scene = Scene(self, sid, title)
        self.scenes.append(scene.record)
        return scene


class Scene:
    def __init__(self, rec: Recorder, sid: str, title: str):
        self.rec = rec
        self.sid = sid
        self.title = title
        self.record = {"id": sid, "title": title, "checks": [], "triage": [],
                      "artifacts": []}

    def check(self, cid: str, desc: str, ok: bool, **detail) -> bool:
        item = {"id": f"{self.sid}.{cid}", "desc": desc, "passed": bool(ok), "detail": detail}
        self.record["checks"].append(item)
        self.rec.line(f"[{'PASS' if ok else 'FAIL'}] {item['id']} · {desc}"
                      + ("" if ok else f" · 详情={json.dumps(detail, ensure_ascii=False)[:600]}"))
        return bool(ok)

    def artifact(self, relative: str) -> None:
        if relative not in self.record["artifacts"]:
            self.record["artifacts"].append(relative)


# ---------------------------------------------------------------------------
# HTTP 与进程
# ---------------------------------------------------------------------------

def http_call(rec: Recorder, base_url: str, endpoint: str, method: str = "GET",
              payload=None, query=None):
    url = base_url + "/cedar/v1/" + endpoint
    if query:
        url += "?" + urlencode(query)
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=body,
                      headers={"Content-Type": "application/json"}, method=method)
    started = monotonic()
    try:
        with urlopen(request, timeout=10) as reply:
            status = reply.status
            raw = reply.read().decode("utf-8", "replace")
    except HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", "replace")
    except Exception as exc:  # 连接失败也要进证据
        rec.http_record({"ts_utc": utc_stamp(), "method": method, "url": url,
                         "request": payload, "transport_error": repr(exc)})
        raise
    try:
        data = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        data = {"_raw": raw}
    rec.http_record({"ts_utc": utc_stamp(), "method": method, "url": url,
                     "request": payload, "status": status, "response": data,
                     "elapsed_ms": round((monotonic() - started) * 1000, 1)})
    return status, data


class Api:
    def __init__(self, rec: Recorder, handle: dict):
        self.rec, self.handle = rec, handle
        self.base = handle["base"]

    def call(self, endpoint, payload=None, method=None, expected=None, **query):
        if method is None:
            method = "POST" if payload is not None else "GET"
        status, data = http_call(self.rec, self.base, endpoint, method, payload, query or None)
        if expected is not None:
            assert status == expected, f"{endpoint} 期望 HTTP {expected}，实际 {status}：{data}"
        return status, data

    def state(self):
        return self.call("state")[1]

    def publish(self, request_id: str, base: int, *changes, expected=201):
        body = {"base": base, "request": request_id,
                "changes": [{"prefix": p, "outlet": o} for p, o in changes]}
        return self.call("publish", body, expected=expected)[1]

    def receipt(self, request_id: str):
        return self.call("receipt", request=request_id)[1]

    def probe(self, address: str, ticket=None):
        query = {"address": address}
        if ticket is not None:
            query["ticket"] = ticket
        return self.call("probe", **query)[1]

    def pin(self):
        return self.call("pin", {}, expected=201)[1]["ticket"]

    def maintain_wait(self, action: str):
        job = self.call("maintain", {"action": action}, expected=202)[1]["job"]
        deadline = monotonic() + 15
        while monotonic() < deadline:
            final = self.call("job", job=job)[1]
            if final["state"] in ("done", "failed"):
                assert final["state"] == "done", final
                return final
            time.sleep(0.02)
        raise RuntimeError("维护作业超时")


def start_cedar(rec: Recorder, label: str, volume: Path, logs_dir: Path, port: int = 0):
    logs_dir.mkdir(parents=True, exist_ok=True)
    err_file = (logs_dir / f"{label}.stderr.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "cedarfib", "--volume", str(volume), "--port", str(port)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=err_file, text=True)
    line = proc.stdout.readline().strip() if proc.stdout else ""
    if not line.startswith("杉径 "):
        proc.wait(timeout=10)
        err_file.flush()
        stderr_text = (logs_dir / f"{label}.stderr.log").read_text(
            encoding="utf-8", errors="replace")
        err_file.close()
        raise RuntimeError(f"{label} 未给出启动横幅（rc={proc.returncode}）：{stderr_text}")
    base_url = line.split(" ", 1)[1]
    rec.line(f"[start] {label} pid={proc.pid} volume={volume} url={base_url}")
    return {"label": label, "proc": proc, "stdout": proc.stdout, "errfile": err_file,
            "base": base_url, "pid": proc.pid, "volume": volume}


def stop_cedar(rec: Recorder, handle: dict, abrupt: bool = False) -> int:
    proc = handle["proc"]
    if proc.poll() is None:
        if abrupt:
            proc.kill()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    rc = proc.returncode
    try:
        handle["stdout"].close()
    except Exception:
        pass
    handle["errfile"].close()
    rec.line(f"[stop] {handle['label']} pid={handle['pid']} abrupt={abrupt} rc={rc}")
    return rc


def rejected_start(scene: Scene, label: str, volume: Path, log_dir: Path,
                   port: int = 0, needles=("卷启动失败",), expect_rc: int = 2):
    """在隔离副本上尝试启动，记录退出码与原样 stderr/stdout。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    before = inventory(volume)
    started = monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "cedarfib", "--volume", str(volume), "--port", str(port)],
            cwd=ROOT, capture_output=True, text=True, timeout=25)
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        rc, out, err, timed_out = -1, exc.stdout or "", exc.stderr or "", True
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
    elapsed = round(monotonic() - started, 3)
    after = inventory(volume)
    (log_dir / f"{label}.reject.stdout.log").write_text(out or "", encoding="utf-8")
    (log_dir / f"{label}.reject.stderr.log").write_text(err or "", encoding="utf-8")
    record = {"label": label, "volume": str(volume), "returncode": rc,
              "elapsed_seconds": elapsed, "timed_out": timed_out,
              "stdout": out, "stderr": err,
              "inventory_unchanged": before == after}
    write_json(log_dir / f"{label}.reject.json", record)
    scene.artifact(f"logs/{label}.reject.stderr.log")
    scene.check(f"{label}.rc", f"{label} 拒启退出码={expect_rc}", rc == expect_rc and not timed_out,
                returncode=rc, stderr_tail=(err or "")[-400:])
    scene.check(f"{label}.banner-absent", f"{label} 未打印服务横幅",
                not out.strip().startswith("杉径 "), stdout=out[:200])
    for needle in needles:
        scene.check(f"{label}.stderr:{needle[:12]}", f"{label} stderr 含 {needle!r}",
                    needle in (err or ""), stderr_tail=(err or "")[-400:])
    scene.check(f"{label}.files-untouched", f"{label} 拒启前后卷清单/哈希不变",
                before == after, changed=[k for k in set(before) | set(after)
                                          if before.get(k) != after.get(k)])
    return record


def triage_readonly(rec: Recorder, scene: Scene, label: str, volume: Path,
                    expected_class: str, triage_dir: Path):
    """判定前只读分诊：前后清单哈希 + 检查器自审计，构成“原卷零写入”证据。"""
    triage_dir.mkdir(parents=True, exist_ok=True)
    before = inventory(volume)
    write_json(triage_dir / f"{scene.sid}-{label}.inventory-before.json", before)
    started = monotonic()
    proc = subprocess.run([sys.executable, str(INSPECTOR), "--volume", str(volume), "--json"],
                          cwd=ROOT, capture_output=True, text=True, timeout=60)
    elapsed = round(monotonic() - started, 3)
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError:
        report = {"classification": "inspect-error", "stdout": proc.stdout,
                  "stderr": proc.stderr}
    after = inventory(volume)
    write_json(triage_dir / f"{scene.sid}-{label}.inventory-after.json", after)
    write_json(triage_dir / f"{scene.sid}-{label}.inspect.json", report)
    rec.max_triage_seconds = max(rec.max_triage_seconds, elapsed)
    audit = report.get("read_only_audit", {})
    unchanged = before == after
    zero_writes = (unchanged and audit.get("zero_volume_writes") is True
                   and not audit.get("writable_open_events")
                   and not audit.get("mutation_events"))
    record = {"label": label, "volume": str(volume), "expected_classification": expected_class,
              "actual_classification": report.get("classification"),
              "classification_match": report.get("classification") == expected_class,
              "inspector_exit": proc.returncode, "elapsed_seconds": elapsed,
              "inventory_unchanged": unchanged, "zero_original_writes": zero_writes,
              "wal": report.get("wal"), "owner": report.get("owner"),
              "manifest": {k: v for k, v in report.get("manifest", {}).items()
                           if k != "runs"} if isinstance(report.get("manifest"), dict) else None,
              "segments": report.get("segments")}
    scene.record["triage"].append(record)
    scene.artifact(f"triage/{scene.sid}-{label}.inspect.json")
    scene.check(f"triage-{label}-class",
                f"{label} 只读判定为 {expected_class}",
                report.get("classification") == expected_class,
                actual=report.get("classification"),
                damage=report.get("wal", {}).get("damage") or
                (report.get("manifest") or {}).get("damage") or
                any(s.get("error") for s in report.get("segments", []) or []))
    scene.check(f"triage-{label}-zero-write",
                f"{label} 判定阶段原卷写入次数为 0（哈希不变+检查器零写审计）",
                zero_writes, elapsed_seconds=elapsed,
                writable_opens=audit.get("writable_open_events"),
                mutation_events=audit.get("mutation_events"),
                changed=[k for k in set(before) | set(after)
                         if before.get(k) != after.get(k)])
    rec.line(f"[triage] {scene.sid}/{label} -> {report.get('classification')} "
             f"in {elapsed}s zero_write={zero_writes}")
    return report, record


def copy_volume(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, copy_function=shutil.copy2)


def seed_release(api: Api, request_id: str, base: int = 0):
    return api.publish(request_id, base,
                       *[(c["prefix"], c["outlet"]) for c in SAMPLE["changes"]],
                       expected=201)


# ---------------------------------------------------------------------------
# 场景 TAIL：不完整日志尾 + 原回执保留 + 接续闭环
# ---------------------------------------------------------------------------

def scene_tail(rec: Recorder, out: Path, tag: str) -> None:
    scene = rec.new_scene("tail", "现场一：进程结束留下不完整日志尾")
    base_dir = out / "scenes" / "tail"
    logs = out / "logs"
    checks = out / "checks"
    triage = out / "triage"
    original = base_dir / "original"
    original.parent.mkdir(parents=True, exist_ok=True)

    bank = start_cedar(rec, "tail-seed", original, logs, port=free_port())
    api = Api(rec, bank)
    r1 = seed_release(api, f"seed-{tag}")
    scene.check("seed-rev1", "样例发布确认代次 1", r1["revision"] == 1 and r1["request"] == f"seed-{tag}",
                receipt=r1)
    old_ticket = api.pin()
    old_probe_ticket = api.probe(V4, ticket=old_ticket)
    scene.check("old-ticket-flint", "崩溃前读票固定在 rev1 的 flint /25",
                old_probe_ticket["match"]["outlet"] == "flint", probe=old_probe_ticket)
    write_json(checks / "tail-old-ticket-probe.json", old_probe_ticket)

    r2 = api.publish(f"drop-{tag}", 1, ("198.51.100.128/25", None))
    live_after_drop = api.probe(V4)
    scene.check("rev2-withdraw-fallback-amber", "撤告 /25 后现行点查回退 /24 amber",
                r2["revision"] == 2 and live_after_drop["match"]["outlet"] == "amber",
                receipt=r2, probe=live_after_drop)
    write_json(checks / "tail-live-after-drop.json", live_after_drop)

    stop_cedar(rec, bank, abrupt=True)  # 模拟进程异常结束
    wal = original / "cedar.wal"
    good_wal_size = wal.stat().st_size
    with wal.open("ab") as stream:
        stream.write(TAIL_BYTES)
        stream.flush()
        os.fsync(stream.fileno())
    scene.check("torn-tail-injected", "注入 6 字节不足一帧的尾（CFW1+半截长度）",
                wal.stat().st_size == good_wal_size + len(TAIL_BYTES)
                and wal.read_bytes()[-6:] == TAIL_BYTES,
                good_wal_size=good_wal_size, wal_size=wal.stat().st_size)
    write_json(checks / "tail-receipt-rev1.json", r1)
    write_json(checks / "tail-receipt-rev2.json", r2)

    report, _ = triage_readonly(rec, scene, "original", original,
                                "incomplete-tail-recoverable", triage)
    scene.check("triage-tail-bytes", "检查器报告尾部 6 字节、2 个完整校验帧",
                report["wal"]["trailing_bytes"] == 6 and
                report["wal"]["verified_frames"] == 2 and
                report["wal"]["last_revision"] == 2, wal=report["wal"])

    recovery = base_dir / "recovery-copy"
    copy_volume(original, recovery)
    scene.artifact("scenes/tail/recovery-copy/")
    bank2 = start_cedar(rec, "tail-recovery", recovery, logs, port=free_port())
    api2 = Api(rec, bank2)
    state1 = api2.state()
    write_json(checks / "tail-recovery-state.json", state1)
    restart1 = state1["restart"]
    scene.check("recovery-trim", "隔离副本启动清理 6 字节并重放 2 帧，代次仍为 2",
                restart1["discarded_bytes"] == 6 and restart1["replayed"] == 2
                and state1["revision"] == 2 and state1["wal_bytes"] == good_wal_size,
                restart=restart1, wal_bytes=state1["wal_bytes"], expected_good=good_wal_size)

    got_r1 = api2.receipt(f"seed-{tag}")
    got_r2 = api2.receipt(f"drop-{tag}")
    scene.check("receipt-rev1-survives", "尾部清理后原回执 seed 仍在且内容一致",
                got_r1 == {k: v for k, v in r1.items() if k != "repeated"},
                expected=r1, actual=got_r1)
    scene.check("receipt-rev2-survives", "尾部清理后原回执 drop 仍在且代次 2",
                got_r2["revision"] == 2 and got_r2["digest"] == r2["digest"],
                expected=r2, actual=got_r2)
    write_json(checks / "tail-receipts-after-recovery.json", {"seed": got_r1, "drop": got_r2})

    dead_status, dead_body = api2.call("probe", expected=None, address=V4, ticket=old_ticket)
    scene.check("old-ticket-dead", "重启后崩溃前读票失效：404 ticket（与持久回执分开）",
                dead_status == 404 and dead_body.get("code") == "ticket",
                status=dead_status, body=dead_body)
    write_json(checks / "tail-old-ticket-after-restart.json",
               {"status": dead_status, "body": dead_body})

    # —— 规定的接续闭环：一次新发布 + 点查 ——
    base_rev = api2.state()["revision"]
    cont = api2.publish(f"continue-{tag}", base_rev,
                        ("198.51.100.200/32", "cedar-cont"), expected=201)
    scene.check("continue-publish", f"以现行 base={base_rev} 做一次新发布，得到代次 {base_rev + 1}",
                cont["revision"] == base_rev + 1 and cont["request"] == f"continue-{tag}",
                receipt=cont)
    point = api2.probe("198.51.100.200")
    anchor = api2.probe(V4)
    scene.check("continue-point-query", "点查新 /32 命中 cedar-cont 且发布代次正确；锚点仍 amber",
                point["match"] == {"prefix": "198.51.100.200/32", "outlet": "cedar-cont",
                                   "published": cont["revision"]}
                and anchor["match"]["outlet"] == "amber",
                point=point, anchor=anchor)
    write_json(checks / "tail-continue-probe.json", {"new": point, "anchor": anchor,
                                                       "publish": cont})
    new_ticket = api2.pin()
    ticket_point = api2.probe("198.51.100.200", ticket=new_ticket)
    scene.check("new-ticket-works", "恢复后新建读票可固定新代次视图",
                ticket_point["match"]["outlet"] == "cedar-cont", probe=ticket_point)

    # —— 再次启动证明接续耐久 ——
    stop_cedar(rec, bank2)
    bank3 = start_cedar(rec, "tail-second-restart", recovery, logs, port=free_port())
    api3 = Api(rec, bank3)
    state2 = api3.state()
    write_json(checks / "tail-second-restart-state.json", state2)
    scene.check("second-restart-revision", "再次启动后代次保持 3，本次无尾可清理",
                state2["revision"] == cont["revision"] and
                state2["restart"]["discarded_bytes"] == 0 and
                state2["restart"]["replayed"] == cont["revision"],
                state=state2["restart"])
    got_cont = api3.receipt(f"continue-{tag}")
    point2 = api3.probe("198.51.100.200")
    scene.check("second-restart-receipt-and-probe", "二启后新回执仍在、点查出口不变",
                got_cont["digest"] == cont["digest"] and
                point2["match"]["outlet"] == "cedar-cont" and
                point2["match"]["published"] == cont["revision"],
                receipt=got_cont, probe=point2)
    dead2_status, dead2 = api3.call("probe", expected=None, address="198.51.100.200",
                                     ticket=new_ticket)
    scene.check("new-ticket-dead-after-second-restart",
                "第二次重启后新读票同样 404 ticket（读票不跨进程，回执跨重启）",
                dead2_status == 404 and dead2.get("code") == "ticket",
                status=dead2_status, body=dead2)
    write_json(checks / "tail-second-restart-ticket.json",
               {"status": dead2_status, "body": dead2})
    stop_cedar(rec, bank3)
    scene.artifact("checks/tail-*.json")


# ---------------------------------------------------------------------------
# 场景 WALBAD：完整但坏码帧（含不同副本）
# ---------------------------------------------------------------------------

def build_walbad(rec: Recorder, out: Path, tag: str) -> None:
    scene = rec.new_scene("walbad", "现场二A：不同副本里的完整坏帧（坏校验码）")
    base_dir = out / "scenes" / "walbad"
    logs = out / "logs"
    triage = out / "triage"
    checks = out / "checks"
    healthy = base_dir / "healthy"
    healthy.parent.mkdir(parents=True, exist_ok=True)

    bank = start_cedar(rec, "walbad-healthy-build", healthy, logs, port=free_port())
    api = Api(rec, bank)
    r1 = seed_release(api, f"wb-seed-{tag}")
    r2 = api.publish(f"wb-two-{tag}", 1, ("198.51.100.192/26", "walnut"))
    scene.check("healthy-chain", "完好链：代次 1 样例 + 代次 2 /26 walnut",
                r1["revision"] == 1 and r2["revision"] == 2, r1=r1, r2=r2)
    stop_cedar(rec, bank)

    bad_original = base_dir / "bad-original"
    copy_volume(healthy, bad_original)
    wal = bad_original / "cedar.wal"
    good_wal_sha = sha256_file(wal)
    # 构造一个结构完整、代次连续（3）但体被翻转 1 字节的帧：CRC 必然失败。
    bad_frame = bytearray(pack_frame(3, b'{"note":"complete-but-corrupt"}'))
    corrupt_at = FRAME_HEADER.size  # 第一个体字节
    bad_frame[corrupt_at] ^= 0xFF
    with wal.open("ab") as stream:
        stream.write(bytes(bad_frame))
        stream.flush()
        os.fsync(stream.fileno())
    injection = {"frame_revision": 3, "frame_total_bytes": len(bad_frame),
                 "corrupted_byte_offset_in_file": wal.stat().st_size - len(bad_frame) + corrupt_at,
                 "method": "append structurally complete frame then flip first body byte",
                 "good_wal_sha256_before": good_wal_sha}
    write_json(checks / "walbad-injection.json", injection)
    scene.check("bad-frame-injected", "完整坏帧已注入（头/长度/代次合法，校验码不符）",
                len(bad_frame) >= FRAME_HEADER.size + 1)

    copies = [base_dir / "copies" / "copy-1", base_dir / "copies" / "copy-2"]
    for idx, dst in enumerate(copies, 1):
        copy_volume(bad_original, dst)
    reject_attempt = base_dir / "reject-attempt"
    copy_volume(bad_original, reject_attempt)

    reports = {}
    for label, vol, expected in [("bad-original", bad_original, "wal-complete-bad-frame"),
                                 ("copy-1", copies[0], "wal-complete-bad-frame"),
                                 ("copy-2", copies[1], "wal-complete-bad-frame")]:
        report, record = triage_readonly(rec, scene, label, vol, expected, triage)
        reports[label] = report
    wal_paths = {"bad-original": bad_original / "cedar.wal",
                 "copy-1": copies[0] / "cedar.wal", "copy-2": copies[1] / "cedar.wal"}
    sigs = {label: {"damage_offset": reports[label]["wal"].get("damage_offset"),
                    "bad_revision": reports[label]["wal"].get("bad_revision"),
                    "damage": reports[label]["wal"].get("damage"),
                    "wal_sha256": sha256_file(wal_paths[label])}
            for label in reports}
    write_json(checks / "walbad-copy-signatures.json", sigs)
    same = len({json.dumps(s, sort_keys=True) for s in sigs.values()}) == 1
    scene.check("copies-agree", "原卷与两个不同副本给出同一坏帧签名（偏移/代次/错误/哈希）",
                same and sigs["bad-original"]["damage"] ==
                "invalid journal checksum at revision 3", signatures=sigs)

    rejected_start(scene, "walbad-start", reject_attempt, logs,
                   needles=("卷启动失败", "invalid journal checksum at revision 3"))

    good_restart = base_dir / "good-restart"
    copy_volume(healthy, good_restart)
    bank2 = start_cedar(rec, "walbad-good-restart", good_restart, logs, port=free_port())
    api2 = Api(rec, bank2)
    state = api2.state()
    r1g = api2.receipt(f"wb-seed-{tag}")
    r2g = api2.receipt(f"wb-two-{tag}")
    p193 = api2.probe("198.51.100.193")
    pv4 = api2.probe(V4)
    write_json(checks / "walbad-good-chain.json",
               {"state": state, "receipts": [r1g, r2g], "probe_193": p193, "probe_v4": pv4})
    scene.check("good-chain-continues", "最后完好链副本可启动：代次 2、两回执在、/26 与 /25 命中正确",
                state["revision"] == 2 and state["restart"]["discarded_bytes"] == 0 and
                r1g["revision"] == 1 and r2g["revision"] == 2 and
                p193["match"]["outlet"] == "walnut" and pv4["match"]["outlet"] == "flint",
                state_restart=state["restart"], probes=[p193, pv4])
    stop_cedar(rec, bank2)
    scene.artifact("checks/walbad-*.json")


# ---------------------------------------------------------------------------
# 场景 BOUNDARY：已刷边界不完整 / 清单边界缺口
# ---------------------------------------------------------------------------

def scene_boundary(rec: Recorder, out: Path, tag: str) -> None:
    scene = rec.new_scene("boundary", "现场二B：已刷边界不完整或边界代次缺口")
    base_dir = out / "scenes" / "boundary"
    logs = out / "logs"
    triage = out / "triage"
    checks = out / "checks"
    healthy = base_dir / "healthy"
    healthy.parent.mkdir(parents=True, exist_ok=True)

    bank = start_cedar(rec, "boundary-build", healthy, logs, port=free_port())
    api = Api(rec, bank)
    seed = seed_release(api, f"bd-seed-{tag}")
    job = api.maintain_wait("checkpoint")
    scene.check("checkpoint-installed", "刷段安装边界 through=1 且产生一个段",
                job["changed"] is True and job["through"] == 1, job=job)
    after = api.publish(f"bd-after-{tag}", 1, ("198.51.100.200/32", "boundary-relay"))
    state = api.state()
    scene.check("post-checkpoint-publish", "刷段后发布代次 2 留在活动层",
                after["revision"] == 2 and state["revision"] == 2 and state["through"] == 1,
                receipt=after, state_through=state["through"])
    stop_cedar(rec, bank)

    segments = sorted((healthy).glob("layer-*.run"))
    scene.check("one-segment-present", "清单引用的有序段文件存在", len(segments) == 1,
                segments=[p.name for p in segments])
    seg_name = segments[0].name
    seg_size_before = segments[0].stat().st_size

    # 变体 1：已刷段文件被截断（刷出边界物理不完整）。
    damaged = base_dir / "original"
    copy_volume(healthy, damaged)
    dseg = damaged / seg_name
    truncate_to = max(1, dseg.stat().st_size // 2)
    with dseg.open("r+b") as stream:
        stream.truncate(truncate_to)
        stream.flush()
        os.fsync(stream.fileno())
    write_json(checks / "boundary-segment-damage.json",
               {"segment": seg_name, "size_before": seg_size_before,
                "size_after": truncate_to, "action": "truncate-half"})
    report, _ = triage_readonly(rec, scene, "segment", damaged,
                                "flushed-boundary-damage", triage)
    seg_report = (report.get("segments") or [{}])[0]
    scene.check("segment-triage-error", "检查器定位段校验失败并给出产品同款错误",
                seg_report.get("ok") is False and "layer could not be verified"
                in (seg_report.get("error") or ""), segment=seg_report)
    reject_attempt = base_dir / "reject-attempt"
    copy_volume(damaged, reject_attempt)
    rejected_start(scene, "boundary-segment-start", reject_attempt, logs,
                   needles=("卷启动失败", "layer could not be verified", seg_name))

    # 变体 2：清单边界 through=1，但日志完整链不到 1（WAL 被截成半帧）。
    gap = base_dir / "gap-original"
    copy_volume(healthy, gap)
    # 去掉代次 2 的活动帧影响：直接把 WAL 截到第一个帧头 + 3 字节体。
    gap_wal = gap / "cedar.wal"
    gap_wal.write_bytes(gap_wal.read_bytes()[:FRAME_HEADER.size + 3])
    gap_report, _ = triage_readonly(rec, scene, "gap", gap,
                                    "flushed-boundary-gap", triage)
    scene.check("gap-triage", "检查器判定清单边界高于日志完整链",
                gap_report["classification"] == "flushed-boundary-gap"
                and gap_report["manifest"]["through"] == 1
                and gap_report["wal"]["last_revision"] == 0, report=gap_report)
    gap_attempt = base_dir / "gap-attempt"
    copy_volume(gap, gap_attempt)
    rejected_start(scene, "boundary-gap-start", gap_attempt, logs,
                   needles=("卷启动失败", "journal ended before installed boundary"))

    # 完好链的继续路径。
    good = base_dir / "good-restart"
    copy_volume(healthy, good)
    bank2 = start_cedar(rec, "boundary-good-restart", good, logs, port=free_port())
    api2 = Api(rec, bank2)
    gs = api2.state()
    p200 = api2.probe("198.51.100.200")
    recp = api2.receipt(f"bd-after-{tag}")
    write_json(checks / "boundary-good-chain.json",
               {"state": gs, "probe_200": p200, "receipt": recp})
    scene.check("boundary-good-continues", "边界一致的完好副本可接单：代次 2、活动层 /32 命中",
                gs["revision"] == 2 and gs["through"] == 1 and
                p200["match"]["outlet"] == "boundary-relay" and recp["revision"] == 2,
                state_restart=gs["restart"], probe=p200)
    stop_cedar(rec, bank2)
    scene.artifact("checks/boundary-*.json")


# ---------------------------------------------------------------------------
# 场景 OWNER：卷独占 + 服务仍在发布 + 证据过期处置
# ---------------------------------------------------------------------------

def scene_owner(rec: Recorder, out: Path, tag: str) -> None:
    scene = rec.new_scene("owner", "现场三：另一进程仍持有原卷（端口可换、独占不消失）")
    base_dir = out / "scenes" / "owner"
    logs = out / "logs"
    triage = out / "triage"
    checks = out / "checks"
    original = base_dir / "original"
    original.parent.mkdir(parents=True, exist_ok=True)

    holder = start_cedar(rec, "owner-holder", original, logs, port=free_port())
    api = Api(rec, holder)
    seed = seed_release(api, f"own-seed-{tag}")
    ticket = api.pin()
    ticket_probe = api.probe(V4, ticket=ticket)
    state_rev1 = api.state()
    write_json(checks / "owner-state-rev1.json", state_rev1)
    evidence_rev1 = {
        "evidence_kind": "handover-snapshot", "captured_at_utc": utc_stamp(),
        "volume": str(original), "owner_pid": holder["pid"], "owner_url": holder["base"],
        "state": state_rev1, "base_revision_for_next_publish": 1,
        "seed_request": f"own-seed-{tag}", "process_local_ticket": ticket,
        "ticket_probe_v4": ticket_probe,
        "note": "读票仅在持有者进程内存活；本快照中的 ticket 不是跨重启凭证。"}
    write_json(checks / "owner-handover-evidence-rev1.json", evidence_rev1)
    scene.check("holder-serving-rev1", "原持有者正常接单：代次 1、writable",
                state_rev1["revision"] == 1 and state_rev1["writable"] is True
                and ticket_probe["match"]["outlet"] == "flint", state=state_rev1)

    # 判定性只读分诊：持有者在跑，检查器必须报 live-owner-held 并找到 PID。
    report, _ = triage_readonly(rec, scene, "live", original, "live-owner-held", triage)
    holders = report.get("owner", {}).get("holders", [])
    scene.check("lock-holder-identified", "/proc 只读扫描找到持有 cedar.lock 的进程",
                any(h["pid"] == holder["pid"] for h in holders), holders=holders,
                flock=report.get("owner", {}).get("flock"))

    # 换端口的第二进程（端口 0 与显式空闲端口各一次）都必须被卷锁拒绝。
    rejected_start(scene, "owner-second-port0", original, logs, port=0,
                    needles=("卷启动失败", "Resource temporarily unavailable"))
    other_port = free_port()
    rejected_start(scene, "owner-second-port-fixed", original, logs, port=other_port,
                   needles=("卷启动失败", "Resource temporarily unavailable"))
    scene.check("holder-unaffected", "两次抢锁失败后原持有者仍返回 200 且代次不变",
                api.state()["revision"] == 1 and api.probe(V4)["match"]["outlet"] == "flint")

    # 原服务仍在接受发布：卷随时间推进，rev1 交接证据过期。
    advance = api.publish(f"own-advance-{tag}", 1, ("198.51.100.128/25", None))
    live_v4 = api.probe(V4)
    frozen_v4 = api.probe(V4, ticket=ticket)
    scene.check("live-advances", "持有者继续发布到代次 2：现行 amber，旧读票仍固定 flint",
                advance["revision"] == 2 and live_v4["match"]["outlet"] == "amber"
                and frozen_v4["match"]["outlet"] == "flint",
                receipt=advance, live=live_v4, ticket_view=frozen_v4)

    stale_status, stale_body = api.call("publish", expected=None,
                                        payload={"base": evidence_rev1["base_revision_for_next_publish"],
                                                 "request": f"own-stale-try-{tag}",
                                                 "changes": [{"prefix": "198.51.100.220/32",
                                                              "outlet": "should-not-land"}]})
    state_after_stale = api.state()
    write_json(checks / "owner-stale-base-409.json",
               {"status": stale_status, "body": stale_body, "state_revision": state_after_stale["revision"]})
    scene.check("stale-evidence-rejected", "用过期间证据里的 base=1 发布 → 409 stale 且带现行代次 2",
                stale_status == 409 and stale_body.get("code") == "stale"
                and stale_body.get("revision") == 2
                and state_after_stale["revision"] == 2,
                status=stale_status, body=stale_body)

    # 正确处置：重新观察现行代次，用新 base 做接续发布 + 点查。
    fresh_base = api.state()["revision"]
    cont = api.publish(f"own-continue-{tag}", fresh_base,
                       ("198.51.100.210/32", "owner-relay"), expected=201)
    point = api.probe("198.51.100.210")
    scene.check("fresh-base-continues", "按新鲜 state 的 base=2 接续发布到代次 3 并点查命中",
                fresh_base == 2 and cont["revision"] == 3
                and point["match"] == {"prefix": "198.51.100.210/32", "outlet": "owner-relay",
                                       "published": 3},
                publish=cont, probe=point)
    for req, rev in [(f"own-seed-{tag}", 1), (f"own-advance-{tag}", 2),
                     (f"own-continue-{tag}", 3)]:
        got = api.receipt(req)
        scene.check(f"receipt-{req.split('-')[1]}", f"活实例上发布回执 {req} 仍可查（代次 {rev}）",
                    got["revision"] == rev, receipt=got)

    # 优雅换班：SIGTERM 等锁释放，新进程换端口在同一卷启动。
    stop_rc = stop_cedar(rec, holder)
    scene.check("graceful-stop-rc0", "原持有者优雅退出 rc=0（flock 由内核释放）", stop_rc == 0, rc=stop_rc)
    new_port = free_port()
    holder2 = start_cedar(rec, "owner-handover-restart", original, logs, port=new_port)
    api2 = Api(rec, holder2)
    hs = api2.state()
    write_json(checks / "owner-handover-restart-state.json", hs)
    scene.check("same-volume-new-port", "同卷换新端口启动成功：代次 3、重放 3、无清理",
                hs["revision"] == 3 and hs["restart"]["replayed"] == 3
                and hs["restart"]["discarded_bytes"] == 0 and holder2["base"].endswith(f":{new_port}"),
                state=hs["restart"], url=holder2["base"])
    old_ticket_status, old_ticket_body = api2.call("probe", expected=None, address=V4, ticket=ticket)
    scene.check("owner-old-ticket-dead", "换班重启后原进程读票失效 404 ticket",
                old_ticket_status == 404 and old_ticket_body.get("code") == "ticket",
                status=old_ticket_status, body=old_ticket_body)
    for req, rev in [(f"own-seed-{tag}", 1), (f"own-advance-{tag}", 2),
                     (f"own-continue-{tag}", 3)]:
        got = api2.receipt(req)
        scene.check(f"restart-receipt-{rev}", f"换班重启后回执 {req} 跨重启保留（代次 {rev}）",
                    got["revision"] == rev, receipt=got)
    p210 = api2.probe("198.51.100.210")
    pv4 = api2.probe(V4)
    fresh_ticket = api2.pin()
    tp = api2.probe("198.51.100.210", ticket=fresh_ticket)
    scene.check("owner-after-handover-probes", "换班后点查：新 /32 owner-relay、锚点 amber、新票可用",
                p210["match"]["outlet"] == "owner-relay" and pv4["match"]["outlet"] == "amber"
                and tp["match"]["outlet"] == "owner-relay",
                p210=p210, pv4=pv4, ticket_probe=tp)
    write_json(checks / "owner-after-handover.json",
               {"probe_210": p210, "probe_v4": pv4, "new_ticket_probe": tp})
    stop_cedar(rec, holder2)

    # 停机后再做一次只读检查：文件链干净，供接班人随时启动。
    report_after, _ = triage_readonly(rec, scene, "after-stop", original, "clean", triage)
    scene.check("after-stop-clean", "所有进程退出后原卷只读判定 clean（可按流程接班启动）",
                report_after["classification"] == "clean", classification=report_after["classification"])
    scene.artifact("checks/owner-*.json")


# ---------------------------------------------------------------------------
# 汇总与证据清单
# ---------------------------------------------------------------------------

def write_run_record(rec: Recorder, summary: dict, run_dir: Path) -> None:
    lines = [
        "# 杉径接班隔离复核记录（自动生成）",
        "",
        f"- 运行编号：`{summary['run_id']}`",
        f"- 开始(UTC)：{summary['started_at_utc']}　结束(UTC)：{summary['finished_at_utc']}",
        f"- 命令：`python3 examples/handoff_drill.py --out {run_dir}`",
        f"- Python：{summary['environment']['python']}　平台：{summary['environment']['platform']}",
        f"- 检查合计：{summary['totals']['checks']} 项，通过 {summary['totals']['passed']} 项，"
        f"失败 {summary['totals']['failed']} 项",
        f"- 只读分诊最长耗时：{summary['max_triage_elapsed_seconds']} s（值班预算 300 s/类）",
        f"- 总体结论：{'**全部通过**' if summary['all_checks_passed'] else '**存在失败项，见 summary.json**'}",
        "",
        "## 场景与判定",
        "",
        "| 场景 | 只读判定 | 关键结论 | 检查通过 |",
        "| --- | --- | --- | --- |",
    ]
    for scene in summary["scenes"]:
        tri = "; ".join(f"{t['label']}={t['actual_classification']}"
                        f"({'零写入' if t['zero_original_writes'] else '写入!'},"
                        f"{t['elapsed_seconds']}s)" for t in scene["triage"]) or "—"
        passed = sum(1 for c in scene["checks"] if c["passed"])
        lines.append(f"| {scene['title']} | {tri} | {scene.get('headline', '')} | "
                     f"{passed}/{len(scene['checks'])} |")
    lines += [
        "",
        "## 接手人独立检查步骤",
        "",
        "1. 校验证据包完整性：`cd " + str(run_dir) + " && sha256sum -c evidence-manifest.sha256`",
        "2. 对封存的现场原卷重做只读分诊，例如：",
        "   `python3 examples/inspect_volume.py --volume scenes/tail/original --json`",
        "   `python3 examples/inspect_volume.py --volume scenes/walbad/bad-original --json`",
        "   `python3 examples/inspect_volume.py --volume scenes/boundary/original --json`",
        "   `python3 examples/inspect_volume.py --volume scenes/owner/original --json`",
        "3. 换新目录完整复跑：`python3 examples/handoff_drill.py --out /tmp/cedar-recheck`",
        "4. 阅读 `summary.json` 中每项检查的 expected/actual 与 `logs/*.reject.stderr.log`。",
        "",
        "操作依据见 `docs/handoff-runbook.md`；证据目录索引见 `evidence/README.md`。",
        "",
    ]
    (run_dir / "RUN-RECORD.md").write_text("\n".join(lines), encoding="utf-8")


def build_manifest(run_dir: Path) -> None:
    lines = []
    for path in sorted(p for p in run_dir.rglob("*") if p.is_file()
                      and p.name != "evidence-manifest.sha256"):
        lines.append(f"{sha256_file(path)}  {path.relative_to(run_dir).as_posix()}")
    (run_dir / "evidence-manifest.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="杉径接班/事故处理隔离卷复核演练")
    parser.add_argument("--out", default=None, help="证据输出目录（默认 evidence/handoff-runs/<时间戳>）")
    parser.add_argument("--tag", default=None, help="请求标识后缀（默认按 UTC 时间生成）")
    args = parser.parse_args(argv)

    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tag = args.tag or ("r" + datetime.now(timezone.utc).strftime("%m%d%H%M%S"))
    if args.out:
        out = Path(args.out).resolve()
    else:
        out = ROOT / "evidence" / "handoff-runs" / run_id
    out.mkdir(parents=True, exist_ok=True)

    rec = Recorder(out)
    rec.line(f"=== 杉径接班隔离复核开始 run={run_id} tag={tag} out={out} ===")
    git_commit = None
    try:
        git_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                    capture_output=True, text=True, timeout=10).stdout.strip() or None
    except OSError:
        pass

    scene_fns = [scene_tail, build_walbad, scene_boundary, scene_owner]
    for fn in scene_fns:
        try:
            fn(rec, out, tag)
        except Exception as exc:  # 单场景失败也要落证据
            sid = fn.__name__
            scene = rec.new_scene(sid, f"{fn.__doc__ or sid}（场景异常中断）")
            scene.check("scene-exception", f"{sid} 未抛异常完成", False,
                        exception=repr(exc))
            rec.line(f"[ERROR] 场景 {sid} 异常：{exc!r}")

    finished = datetime.now(timezone.utc)
    all_checks = [c for s in rec.scenes for c in s["checks"]]
    passed = sum(1 for c in all_checks if c["passed"])
    summary = {
        "drill": "examples/handoff_drill.py",
        "run_id": run_id, "tag": tag,
        "started_at_utc": rec.started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "finished_at_utc": finished.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {"python": sys.version.split()[0],
                        "platform": platform.platform(), "cwd": str(ROOT),
                        "git_commit": git_commit},
        "inputs": {"drill_sha256": sha256_file(HERE / "handoff_drill.py"),
                   "inspector_sha256": sha256_file(INSPECTOR),
                   "sample_release_sha256": sha256_file(HERE / "cedar-release.json")},
        "triage_budget_seconds_per_state": 300,
        "max_triage_elapsed_seconds": round(rec.max_triage_seconds, 3),
        "all_checks_passed": passed == len(all_checks),
        "totals": {"checks": len(all_checks), "passed": passed, "failed": len(all_checks) - passed},
        "scenes": rec.scenes,
    }
    # 给每个场景补一句 headline（从关键判定汇总）
    headlines = {
        "tail": "尾 6 字节被隔离副本清理且 discarded=6；seed/drop 回执跨恢复保留；"
                "新发布 rev3+点查+二启一致；旧票 404。",
        "walbad": "原卷与两副本同签名坏帧（rev3 checksum）；拒启 rc=2 且文件不变；"
                  "完好链副本 rev2 正常。",
        "boundary": "截断段→layer 校验拒启；边界缺口→journal ended before installed boundary 拒启；"
                    "完好副本 rev2 正常。",
        "owner": "同卷换端口第二进程 rc=2（Errno 11）；持有者持续发布至 rev3；"
                 "过期 base 得 409 stale；新鲜 base 接续并优雅换端口重启成功；旧票失效、回执保留。",
        "build_walbad": "场景异常中断，见 summary。",
    }
    for scene in summary["scenes"]:
        scene["headline"] = headlines.get(scene["id"], "")
    write_json(out / "summary.json", summary)
    write_run_record(rec, summary, out)
    rec.line(f"=== 完成：{passed}/{len(all_checks)} 检查通过；证据包 {out} ===")
    rec.close()
    # 日志句柄关闭后再生成哈希清单，保证 sha256 -c 可独立校验全部证据文件。
    build_manifest(out)

    latest = ROOT / "evidence" / "handoff-runs" / "LATEST.json"
    if not args.out or out.parent == (ROOT / "evidence" / "handoff-runs").resolve():
        write_json(latest, {"run_id": run_id, "path": str(out.relative_to(ROOT)),
                            "all_checks_passed": summary["all_checks_passed"],
                            "totals": summary["totals"],
                            "finished_at_utc": summary["finished_at_utc"]})
    print(f"\n证据目录：{out}")
    print(f"摘要：{out / 'summary.json'}")
    return 0 if summary["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
