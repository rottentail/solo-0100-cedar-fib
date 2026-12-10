#!/usr/bin/env python3
"""杉径卷只读检查器 —— 接班 5 分钟分诊的第一工具。

严格只读：本程序只以 ``rb`` / ``O_RDONLY`` 方式打开卷内文件，不启动
``cedarfib``、不截断日志、不安装清单、不清理段。它复用产品自己的帧格式与
段校验逻辑，因此给出的分类与真实启动时的拒绝/恢复原因一致。

用法::

    python3 examples/inspect_volume.py --volume /path/to/cedar-volume --json
    python3 examples/inspect_volume.py --volume /path/to/cedar-volume

退出码：
  0  卷文件链完整、仅末尾不足一帧（可由启动清理），或锁被活实例持有；
  3  发现拒启类损坏（完整坏帧 / 清单或已刷段边界错误 / 边界代次缺口）；
  2  参数或读取错误。

判定纪律见 ``docs/handoff-runbook.md``：在本检查完成并固化证据之前，
不得对原卷启动服务或做任何修复写入。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cedarfib.encoding import decode, fingerprint  # noqa: E402
from cedarfib.errors import DamagedVolume  # noqa: E402
from cedarfib.frames import HEADER, MAGIC, checksum  # noqa: E402
from cedarfib.limits import FRAME_BYTES  # noqa: E402
from cedarfib.manifest import Descriptor  # noqa: E402
from cedarfib import segments  # noqa: E402

READ_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

# --- 只读自审计：记录本进程所有可能触盘的事件，供证据复核 -----------------
AUDIT_EVENTS: list[dict] = []


def _audit_hook(event, args):
    if event == "open":
        path = str(args[0]) if args else ""
        mode = args[1] if len(args) > 1 else "r"
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else None
        writable = False
        if isinstance(mode, str):
            writable = any(ch in mode for ch in ("w", "a", "+"))
        if flags is not None:
            writable = writable or bool(flags & READ_WRITE_FLAGS)
        AUDIT_EVENTS.append({"event": event, "path": path, "mode": mode,
                             "flags": flags, "writable_open": writable})
    elif event == "os.open":
        path = str(args[0]) if args else ""
        flags = args[1] if len(args) > 1 else 0
        AUDIT_EVENTS.append({"event": event, "path": path, "flags": flags,
                             "writable_open": bool(flags & READ_WRITE_FLAGS)})
    elif any(token in event for token in ("write", "truncate", "unlink", "rename",
                                          "chmod", "mkdir", "replace", "rmdir")):
        AUDIT_EVENTS.append({"event": event, "args": [repr(a)[:200] for a in args]})


sys.addaudithook(_audit_hook)


FIRST_STEP = {
    "clean": "卷链完整且无持有者：可按接班流程启动，或把当前端口交给在跑实例。",
    "empty": "目录中没有杉径卷文件：这是未初始化空卷，可直接启动（首启会写清单）。",
    "incomplete-tail-recoverable": (
        "第一步：保持原卷不再被其他进程打开；先固化清单与哈希，再在隔离副本上"
        "复核启动清理；确认 discarded_bytes 等于尾字节数后，才在原卷启动恢复，"
        "随后核对原回执与点查。"),
    "wal-complete-bad-frame": (
        "第一步：立即停止一切重启、截断和‘修一下’操作；原样封存该卷及所有副本，"
        "记录坏帧偏移/代次/校验；在隔离副本复现拒启并保留 stderr，转后续调查，"
        "从最后一条完好链恢复接单。"),
    "flushed-boundary-damage": (
        "第一步：停止启动尝试并封存卷与副本（损坏在清单引用的已刷段）；"
        "保留 layer 文件名、摘要与拒启日志；从最后完好副本恢复，不要手工改清单。"),
    "flushed-boundary-gap": (
        "第一步：停止启动尝试并封存（清单已刷边界代次高于日志完整链）；"
        "核对是否拿错副本或被截断；从边界一致的完好副本恢复后再接单。"),
    "manifest-damaged": (
        "第一步：停止启动尝试并封存 cedar.manifest 及其副本；"
        "清单摘要/格式校验失败时产品拒绝启动，转调查并用完好清单+段链恢复。"),
    "live-owner-held": (
        "第一步：不要启动第二个实例（换端口也无效）；通过持有者的 HTTP 端口 "
        "GET state 核对现行代次，联系在岗进程交接；需要换班重启时先优雅 SIGTERM "
        "等锁释放，再在同一卷启动。"),
}


def sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def audit_wal(data: bytes) -> dict:
    """镜像 frames.walk 的判定，但保留偏移与结构化结论（不抛异常）。"""
    result = {"bytes": len(data), "verified_frames": 0, "last_revision": 0,
              "consumed_bytes": 0, "trailing_bytes": 0, "frames": [],
              "status": "ok", "damage": None}
    offset = 0
    expected = 1
    consumed = 0
    while len(data) - offset >= HEADER.size:
        magic, size, revision, crc = HEADER.unpack_from(data, offset)
        header_end = offset + HEADER.size
        if magic != MAGIC:
            result.update(status="wal-complete-bad-frame",
                          damage=f"invalid journal header at byte {offset} "
                                 f"(magic={magic!r})", damage_offset=offset)
            return result
        if not 1 <= size <= FRAME_BYTES:
            result.update(status="wal-complete-bad-frame",
                          damage=f"invalid journal header at byte {offset} "
                                 f"(size={size})", damage_offset=offset)
            return result
        if revision != expected:
            result.update(status="wal-complete-bad-frame",
                          damage=f"invalid journal header at byte {offset} "
                                 f"(revision={revision}, expected={expected})",
                          damage_offset=offset)
            return result
        end = header_end + size
        if end > len(data):
            result["consumed_bytes"] = consumed
            result["trailing_bytes"] = len(data) - consumed
            result["partial"] = {"offset": offset, "header_size": HEADER.size,
                                "declared_body": size,
                                "available_body": max(0, len(data) - header_end),
                                "tail_hex_prefix": data[offset:offset + 16].hex()}
            result["status"] = "incomplete-tail"
            return result
        body = data[header_end:end]
        actual_crc = checksum(revision, body)
        frame_info = {"revision": revision, "offset": offset, "size": size,
                      "crc_ok": actual_crc == crc}
        if actual_crc != crc:
            frame_info["expected_crc"] = crc
            frame_info["actual_crc"] = actual_crc
            result["frames"].append(frame_info)
            result.update(status="wal-complete-bad-frame",
                          damage=f"invalid journal checksum at revision {revision}",
                          damage_offset=offset, bad_revision=revision)
            result["consumed_bytes"] = consumed
            result["trailing_bytes"] = len(data) - end
            return result
        result["frames"].append(frame_info)
        result["verified_frames"] += 1
        result["last_revision"] = revision
        consumed = end
        expected += 1
        offset = end
    result["consumed_bytes"] = consumed
    result["trailing_bytes"] = len(data) - consumed
    if result["trailing_bytes"]:
        result["partial"] = {"offset": consumed,
                             "available_tail": result["trailing_bytes"],
                             "tail_hex_prefix": data[consumed:consumed + 16].hex()}
        result["status"] = "incomplete-tail"
    return result


def parse_manifest_readonly(root: Path) -> tuple[dict | None, dict | None]:
    """只解析与校验清单，绝不走 manifest.load 的缺省建清单副作用。"""
    path = root / "cedar.manifest"
    if not path.exists():
        if (root / "cedar.wal").exists() or any(root.glob("layer-*.run")):
            return None, {"status": "manifest-damaged",
                          "damage": "manifest missing from used volume"}
        return {"absent": True}, None
    raw = path.read_bytes()
    if b"\n" not in raw:
        return None, {"status": "manifest-damaged",
                      "damage": "manifest 缺少摘要行"}
    digest_line, payload = raw.split(b"\n", 1)
    if digest_line != fingerprint(payload).encode("ascii"):
        return None, {"status": "manifest-damaged",
                      "damage": "manifest fingerprint mismatch"}
    try:
        doc = decode(payload)
        identity, generation, through = doc["identity"], doc["generation"], doc["through"]
        if not isinstance(identity, str) or len(identity) != 32:
            raise ValueError("identity")
        if type(generation) is not int or generation < 0 or type(through) is not int or through < 0:
            raise ValueError("counters")
        refs = tuple(Descriptor(**item) for item in doc["runs"])
        marks = [ref.through for ref in refs]
        if any(type(mark) is not int or mark <= 0 for mark in marks) or \
                marks != sorted(set(marks)) or (marks[-1] if marks else 0) != through:
            raise ValueError("segment boundaries")
        names = [ref.name for ref in refs]
        name_ok = all(re.fullmatch(r"layer-[a-f0-9]{32}\.run", n) for n in names)
        if any(len(ref.digest) != 64 for ref in refs) or not name_ok \
                or len(set(names)) != len(names):
            raise ValueError("invalid segment descriptor")
        return {"identity": identity, "generation": generation, "through": through,
                "runs": [vars(ref) for ref in refs]}, None
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        return None, {"status": "manifest-damaged",
                      "damage": f"manifest could not be verified: {exc}"}


def audit_segments(root: Path, manifest_doc: dict) -> list[dict]:
    reports = []
    floor = 0
    for item in manifest_doc["runs"]:
        ref = Descriptor(**item)
        report = {"name": ref.name, "through": ref.through, "ok": False}
        path = root / ref.name
        if not path.exists():
            report["error"] = "layer file missing"
            reports.append(report)
            continue
        report["bytes"] = path.stat().st_size
        try:
            layer = segments.load(root, ref, floor)
            report["ok"] = True
            report["entries"] = len(layer.entries)
        except DamagedVolume as exc:
            report["error"] = str(exc)
        except OSError as exc:  # 读取层面的问题也按边界损坏报告
            report["error"] = f"layer could not be verified: {ref.name}: {exc}"
        floor = ref.through
        reports.append(report)
    return reports


def find_lock_holders(lock_path: Path) -> list[dict]:
    holders = []
    proc = Path("/proc")
    if not proc.is_dir():
        return holders
    for fd in proc.glob("[0-9]*/fd/*"):
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target != str(lock_path):
            continue
        try:
            pid = int(fd.parts[2])
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace").strip()
            holders.append({"pid": pid, "cmdline": cmdline})
        except (OSError, IndexError, ValueError):
            continue
    return holders


def probe_lock(lock_path: Path) -> dict:
    if not lock_path.exists():
        return {"lock_file": False, "flock": "no-lock-file", "holders": []}
    holders = find_lock_holders(lock_path)
    fd = os.open(lock_path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"lock_file": True, "flock": "held", "holders": holders}
        except OSError as exc:
            return {"lock_file": True, "flock": f"probe-error: {exc}", "holders": holders}
        fcntl.flock(fd, fcntl.LOCK_UN)
        return {"lock_file": True, "flock": "free-acquired-and-released", "holders": holders}
    finally:
        os.close(fd)


def inspect(volume: Path) -> dict:
    started = time.perf_counter()
    result = {"tool": "examples/inspect_volume.py", "volume": str(volume.resolve()),
              "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "files": [], "classification": None, "first_step": None}
    if not volume.exists():
        result.update(classification="missing",
                      first_step="卷目录不存在：先确认路径与挂载，不要在错误路径上启动。")
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return result

    for path in sorted(volume.iterdir()):
        if path.is_file():
            result["files"].append({"name": path.name, "size": path.stat().st_size})

    owner = probe_lock(volume / "cedar.lock")
    result["owner"] = owner

    manifest_doc, manifest_error = parse_manifest_readonly(volume)
    wal_path = volume / "cedar.wal"
    wal = audit_wal(wal_path.read_bytes()) if wal_path.exists() else \
        {"bytes": 0, "verified_frames": 0, "last_revision": 0, "consumed_bytes": 0,
         "trailing_bytes": 0, "frames": [], "status": "ok", "damage": None}
    result["wal"] = wal

    if manifest_error:
        file_class = manifest_error["status"]
        result["manifest"] = {"ok": False, **manifest_error}
        segments_report = []
    elif manifest_doc.get("absent"):
        result["manifest"] = {"ok": True, "absent": True}
        segments_report = []
        file_class = "empty" if not result["files"] else "clean"
    else:
        result["manifest"] = {"ok": True, **manifest_doc}
        segments_report = audit_segments(volume, manifest_doc)
        result["segments"] = segments_report
        if any(not seg["ok"] for seg in segments_report):
            file_class = "flushed-boundary-damage"
        elif wal["status"] == "wal-complete-bad-frame":
            file_class = "wal-complete-bad-frame"
        elif wal["last_revision"] < manifest_doc["through"]:
            file_class = "flushed-boundary-gap"
        elif wal["trailing_bytes"] > 0 or wal["status"] == "incomplete-tail":
            file_class = "incomplete-tail-recoverable"
        else:
            file_class = "clean"

    result["file_classification"] = file_class
    if owner["flock"] == "held":
        classification = "live-owner-held"
    else:
        classification = file_class
    result["classification"] = classification
    result["first_step"] = FIRST_STEP[classification]

    writable_opens = [e for e in AUDIT_EVENTS if e.get("writable_open")]
    mutation_events = [e for e in AUDIT_EVENTS
                       if e["event"] not in ("open", "os.open") and
                       any(t in e["event"] for t in
                           ("write", "truncate", "unlink", "rename", "chmod",
                            "mkdir", "replace", "rmdir"))]
    result["read_only_audit"] = {
        "open_events": len([e for e in AUDIT_EVENTS if e["event"] in ("open", "os.open")]),
        "writable_open_events": writable_opens,
        "mutation_events": mutation_events,
        "zero_volume_writes": not writable_opens and not mutation_events,
    }
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return result


def human_report(report: dict) -> str:
    lines = [f"杉径卷只读检查：{report['volume']}",
             f"时间(UTC)：{report['checked_at_utc']}  耗时 {report['elapsed_ms']} ms",
             f"判定：{report['classification']}"]
    owner = report.get("owner", {})
    if owner:
        holders = owner.get("holders", [])
        if holders:
            lines.append("卷锁：被活进程持有 → " +
                         "; ".join(f"pid={h['pid']} cmd={h['cmdline']}" for h in holders))
        else:
            lines.append(f"卷锁：{owner.get('flock')}")
    wal = report.get("wal", {})
    if wal:
        lines.append(
            f"日志：{wal.get('verified_frames', 0)} 个完整校验帧，"
            f"末代次 {wal.get('last_revision', 0)}，"
            f"已消费 {wal.get('consumed_bytes', 0)} B，"
            f"尾部待清理 {wal.get('trailing_bytes', 0)} B"
            + (f"；损坏：{wal.get('damage')}" if wal.get("damage") else ""))
    manifest = report.get("manifest", {})
    if manifest and not manifest.get("absent"):
        lines.append(f"清单：generation={manifest.get('generation')} "
                     f"through={manifest.get('through')} runs={len(manifest.get('runs', []))}"
                     + (f"；错误：{manifest.get('damage')}" if not manifest.get("ok") else ""))
    for seg in report.get("segments", []):
        if not seg["ok"]:
            lines.append(f"段损坏：{seg['name']} → {seg.get('error')}")
    audit = report.get("read_only_audit", {})
    lines.append(f"只读自审计：零写入={audit.get('zero_volume_writes')}")
    lines.append(report["first_step"])
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="杉径卷只读分诊检查器")
    parser.add_argument("--volume", required=True, help="杉径卷目录（cedar.manifest 所在目录）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)
    try:
        report = inspect(Path(args.volume))
    except (OSError, ValueError) as exc:
        print(json.dumps({"classification": "inspect-error", "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False))
    else:
        print(human_report(report))
    return 3 if report["classification"] in {
        "wal-complete-bad-frame", "flushed-boundary-damage",
        "flushed-boundary-gap", "manifest-damaged"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
