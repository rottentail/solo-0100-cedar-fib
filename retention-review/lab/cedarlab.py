"""Cedar FIB log-retention decision lab — shared helpers.

This package is decision-support instrumentation only. It never modifies the
cedarfib application: volumes are driven through the real HTTP service or
constructed/read through cedarfib's own verified format modules.

All paths are local to this machine; the lab root defaults to /tmp so that the
multi-MiB evidence volumes stay out of the git worktree. Override with
CEDAR_LAB_ROOT.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import select
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[2]
REVIEW_DIR = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = REVIEW_DIR / "evidence"
RAW_DIR = EVIDENCE_DIR / "raw"
LAB_ROOT = Path(os.environ.get("CEDAR_LAB_ROOT", "/tmp/cedar-retention-lab"))
VOL_ROOT = LAB_ROOT / "volumes"
COPY_ROOT = LAB_ROOT / "copies"
SWEEP_ROOT = LAB_ROOT / "sweep"

for directory in (EVIDENCE_DIR, RAW_DIR, LAB_ROOT, VOL_ROOT, COPY_ROOT, SWEEP_ROOT):
    directory.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, str(REPO_ROOT))

from cedarfib.encoding import encode  # noqa: E402
from cedarfib.frames import HEADER as FRAME_HEADER, walk as frame_walk  # noqa: E402

# ---------------------------------------------------------------------------
# Workload: one identical final forwarding table for BOTH comparison volumes.
# Every historical round re-publishes this same canonical cover set, so the
# long volume grows through covering publications, not unrelated files.
# ---------------------------------------------------------------------------

COVER_ROUTES: list[tuple[str, str]] = [
    ("0.0.0.0/0", "core4"),
    ("::/0", "core6"),
    ("10.0.0.0/8", "oak"),
    ("172.16.0.0/12", "oak"),
    ("198.51.100.0/24", "amber"),
    ("198.51.100.128/25", "flint"),
    ("198.51.100.192/26", "flint"),
    ("198.51.100.192/27", "cedar"),
    ("203.0.113.0/24", "birch"),
    ("203.0.113.0/25", "birch-edge"),
    ("2001:db8::/32", "spruce"),
    ("2001:db8:0:1::/64", "spruce"),
    ("2001:db8:0:1::1/128", "cedar6"),
    ("2001:db8:abcd::/48", "larch"),
]

COVER_CHANGES = [{"prefix": prefix, "outlet": outlet} for prefix, outlet in COVER_ROUTES]

# Addresses chosen so each cover prefix (including ancestors and defaults) is
# hit deterministically. Expected hit is derived from the final table at run
# time and compared between the two volumes.
SAMPLE_ADDRESSES = [
    "8.8.8.8",            # 0.0.0.0/0 core4
    "10.1.2.3",           # 10.0.0.0/8 oak
    "172.31.255.255",     # 172.16.0.0/12 oak
    "198.51.100.1",       # 198.51.100.0/24 amber (the /25 starts at .128)
    "198.51.100.129",     # 198.51.100.128/25 flint
    "198.51.100.200",     # 198.51.100.192/27 cedar
    "198.51.100.240",     # 198.51.100.192/26 flint (outside the /27)
    "203.0.113.5",        # 203.0.113.0/25 birch-edge
    "203.0.113.200",      # 203.0.113.0/24 birch
    "2001:db8::1",        # 2001:db8::/32 spruce
    "2001:db8:0:1::2",    # 2001:db8:0:1::/64 spruce
    "2001:db8:0:1::1",    # 2001:db8:0:1::1/128 cedar6
    "2001:db8:abcd::1",   # 2001:db8:abcd::/48 larch
    "2001:db9::1",        # ::/0 core6 (no db8 cover)
]

TARGET_RECOVERY_MS = 500.0


# ---------------------------------------------------------------------------
# Evidence helpers
# ---------------------------------------------------------------------------

def write_json(name: str, payload) -> Path:
    path = EVIDENCE_DIR / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False),
                    encoding="utf-8")
    return path


def read_json(name: str):
    return json.loads((EVIDENCE_DIR / name).read_text(encoding="utf-8"))


def stats(values: list[float]) -> dict:
    values = [float(v) for v in values]
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    n = len(ordered)

    def pct(p: float) -> float:
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return ordered[idx]

    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    return {
        "n": n,
        "min_ms": round(min(values), 3),
        "median_ms": round(median(values), 3),
        "p95_ms": round(pct(95), 3),
        "max_ms": round(max(values), 3),
        "mean_ms": round(mean, 3),
        "stdev_ms": round(var ** 0.5, 3),
        "raw_ms": [round(v, 3) for v in values],
    }


def fs_type(path: Path) -> str:
    try:
        out = subprocess.run(["stat", "-f", "-c", "%T", str(path)],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


def environment_info() -> dict:
    import cedarfib  # noqa: F401
    import cedarfib.__main__  # noqa: F401
    git_head = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
    git_status = subprocess.run(["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
                                capture_output=True, text=True).stdout.strip()
    return {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "lab_root": str(LAB_ROOT),
        "lab_fs_type": fs_type(LAB_ROOT),
        "repo_fs_type": fs_type(REPO_ROOT),
        "repo_root": str(REPO_ROOT),
        "git_head": git_head,
        "git_status_porcelain": git_status,
        "target_recovery_ms": TARGET_RECOVERY_MS,
    }


def cold_evict(path: Path) -> dict:
    """Best-effort evict clean page-cache pages for files under path.

    Uses posix_fadvise(DONTNEED) via libc so restart timings approximate a
    cold read without root / drop_caches. Returns per-call outcomes.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return {"attempted": 0, "evicted": 0, "supported": False}
    attempted = evicted = 0
    errors: dict[int, int] = {}
    for item in sorted(Path(path).rglob("*")):
        if not item.is_file():
            continue
        attempted += 1
        fd = os.open(item, os.O_RDONLY)
        try:
            rc = libc.posix_fadvise(fd, 0, 0, 4)  # POSIX_FADV_DONTNEED
            if rc == 0:
                evicted += 1
            else:
                err = ctypes.get_errno()
                errors[err] = errors.get(err, 0) + 1
        finally:
            os.close(fd)
    return {"attempted": attempted, "evicted": evicted, "supported": True,
            "fadvise_errors": errors}


def wal_inventory(path: Path) -> dict:
    data = Path(path).read_bytes() if Path(path).exists() else b""
    frames = []
    for revision, body, end in frame_walk(data):
        frames.append({"revision": revision, "body_bytes": len(body), "end": end})
    return {
        "path": str(path),
        "bytes": len(data),
        "frames": len(frames),
        "first_revision": frames[0]["revision"] if frames else None,
        "last_revision": frames[-1]["revision"] if frames else None,
        "trailing_bytes": len(data) - (frames[-1]["end"] if frames else 0),
        "avg_frame_bytes": round(len(data) / len(frames), 1) if frames else 0,
    }


def frame_spans(data: bytes):
    """Yield (offset, end, magic, size, revision, crc) for headers in data."""
    offset = 0
    while len(data) - offset >= FRAME_HEADER.size:
        magic, size, revision, crc = FRAME_HEADER.unpack_from(data, offset)
        end = offset + FRAME_HEADER.size + size
        yield offset, end, magic, size, revision, crc
        if end > len(data):
            return
        offset = end


def dir_size(path: Path) -> int:
    total = 0
    for item in Path(path).rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def copy_volume(src: Path, dst: Path) -> Path:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    return dst


# ---------------------------------------------------------------------------
# HTTP workbench for the real service
# ---------------------------------------------------------------------------

@dataclass
class CallResult:
    status: int
    body: dict | None
    elapsed_ms: float
    error: str | None = None


class ServerProcess:
    """A real `python -m cedarfib` child on an ephemeral loopback port."""

    def __init__(self, volume: Path, tag: str = "lab", log_path: Path | None = None):
        self.volume = Path(volume)
        self.tag = tag
        self.log_path = log_path or (RAW_DIR / f"server-{tag}.log")
        self.proc: subprocess.Popen | None = None
        self.url: str | None = None
        self._log_fp = None
        self.spawned_at = 0.0
        self.ready_ms: float | None = None

    def start(self, deadline_s: float = 30.0) -> "ServerProcess":
        self.volume.mkdir(parents=True, exist_ok=True)
        self._log_fp = open(self.log_path, "ab")
        t0 = time.perf_counter()
        self.spawned_at = t0
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "cedarfib", "--port", "0",
             "--volume", str(self.volume)],
            cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=self._log_fp,
            text=True,
        )
        assert self.proc.stdout is not None
        ready_line = None
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.proc.stdout], [], [], 0.2)
            if ready:
                line = self.proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if line.startswith("杉径 "):
                    ready_line = line
                    break
                # Any other stdout line is unexpected; keep waiting for banner.
            if self.proc.poll() is not None:
                err_tail = self._read_log_tail()
                raise RuntimeError(f"server {self.tag} exited early rc={self.proc.returncode}: {err_tail}")
        self.ready_ms = (time.perf_counter() - t0) * 1000.0
        if ready_line is None:
            raise RuntimeError(f"server {self.tag} did not print ready line; log: {self._read_log_tail()}")
        self.url = ready_line.split(" ", 1)[1].strip()
        return self

    def _read_log_tail(self, n: int = 4000) -> str:
        try:
            self._log_fp.flush()
            with open(self.log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - n))
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return "<log unavailable>"

    def call(self, endpoint: str, payload=None, expected: int | None = None,
             query: dict | None = None, timeout: float = 10.0) -> CallResult:
        assert self.url is not None, "server not started"
        url = f"{self.url}/cedar/v1/{endpoint}"
        if query:
            url += "?" + urlencode({k: v for k, v in query.items() if v is not None})
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(url, data=data, headers={"Content-Type": "application/json"})
        t0 = time.perf_counter()
        try:
            with urlopen(request, timeout=timeout) as reply:
                raw = reply.read()
                status = reply.status
            body = json.loads(raw.decode("utf-8")) if raw else None
            result = CallResult(status, body, (time.perf_counter() - t0) * 1000)
        except HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw.decode("utf-8")) if raw else None
            except json.JSONDecodeError:
                body = None
            result = CallResult(exc.code, body, (time.perf_counter() - t0) * 1000)
        except (URLError, TimeoutError, OSError) as exc:
            result = CallResult(0, None, (time.perf_counter() - t0) * 1000, repr(exc))
        if expected is not None and result.status != expected:
            raise AssertionError(
                f"{self.tag} {endpoint}: expected {expected}, got {result.status}, "
                f"body={result.body} error={result.error}")
        return result

    def state(self) -> dict:
        return self.call("state", expected=200).body

    def publish(self, base: int, request: str, changes: list[dict], expected: int = 201) -> CallResult:
        return self.call("publish", {"base": base, "request": request, "changes": changes},
                         expected=expected)

    def receipt(self, request: str, expected: int = 200) -> CallResult:
        return self.call("receipt", query={"request": request}, expected=expected)

    def probe(self, address: str, ticket: str | None = None, expected: int = 200) -> CallResult:
        return self.call("probe", query={"address": address, "ticket": ticket}, expected=expected)

    def pin(self) -> str:
        return self.call("pin", {}, expected=201).body["ticket"]

    def unpin(self, ticket: str, expected: int = 200) -> CallResult:
        return self.call("unpin", {"ticket": ticket}, expected=expected)

    def maintain(self, action: str, wait_s: float = 30.0) -> dict:
        job = self.call("maintain", {"action": action}, expected=202).body["job"]
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            final = self.call("job", query={"job": job}, expected=200).body
            if final["state"] in ("done", "failed"):
                assert final["state"] == "done", f"maintenance {action} failed: {final}"
                return final
            time.sleep(0.005)
        raise RuntimeError(f"maintenance {action} {job} timed out")

    def table(self, ticket: str | None = None) -> dict:
        return self.call("table", query={"ticket": ticket}, expected=200).body

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self._close_log()

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.communicate(timeout=10)
        if self.proc is not None and self.proc.stdout is not None:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
        self._close_log()

    def _close_log(self):
        if self._log_fp is not None:
            try:
                self._log_fp.close()
            except OSError:
                pass
            self._log_fp = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()


def route_map(table_body: dict) -> dict[str, str]:
    return {row["prefix"]: row["outlet"] for row in table_body["table"]["routes"]}


def probe_hit(response_body: dict) -> tuple[str | None, str | None]:
    match = response_body.get("match")
    if not match:
        return None, None
    return match["prefix"], match["outlet"]


def run_subprocess_expect_exit(volume: Path, timeout_s: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "cedarfib", "--port", "0", "--volume", str(volume)],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=timeout_s)
