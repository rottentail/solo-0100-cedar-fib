"""Durable scheduled releases (定时发布).

A schedule records the exact release batch accepted by the same contract as
``POST publish`` (base revision, request token and canonical changes) together
with an absolute due time.  A single background tick arbitrates due schedules
against cancellation under one lock; every execution goes through
:meth:`cedarfib.volume.Volume.commit` carrying the batch's original request
token.  Because receipts are keyed by that token and rebuilt from the write
ahead log on restart, a schedule can be retried or replayed after a crash and
still converge on one terminal state and at most one receipt.

Persistence is one atomically replaced, checksummed JSON document
(``cedar.schedules``).  Creation and cancellation are fsynced before their HTTP
response returns; terminal execution state is reconciled idempotently even if
the process dies between the volume commit and the schedule document update.
"""
from dataclasses import dataclass
from datetime import datetime
import logging
import math
import secrets
import threading
import time

from .disk import atomic_file, bounded_read
from .encoding import decode, encode, fingerprint
from .errors import DamagedVolume, Fault
from .limits import SCHEDULE_BYTES
from .release import Release, parse_release

log = logging.getLogger("cedar.schedule")

FORMAT = "cedar-schedules-1"

WAITING = "waiting"
EXECUTED = "executed"
CONFLICT = "conflict"
CANCELLED = "cancelled"
STATES = (WAITING, EXECUTED, CONFLICT, CANCELLED)
TERMINAL_STATES = frozenset((EXECUTED, CONFLICT, CANCELLED))

# Accepted spellings for the due-time field across API generations.
TIME_FIELDS = ("run_at", "scheduled_at", "schedule_at", "scheduled_for",
               "execute_at", "exec_at", "fire_at", "start_at", "due_at",
               "deliver_at", "when", "at")
KEY_FIELDS = ("id", "schedule_id", "schedule", "sid")

# Epoch bounds: 2000-01-01 .. 2100-01-01, in milliseconds.
MIN_RUN_AT_MS = 946_684_800_000
MAX_RUN_AT_MS = 4_102_444_800_000


def parse_run_at(value):
    """Normalize a due time to epoch milliseconds (UTC absolute instant)."""
    if isinstance(value, bool):
        raise Fault(422, "schedule-time", "执行时间格式不合法。")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            raise Fault(422, "schedule-time", "执行时间格式不合法。")
        if value >= 10_000_000_000:  # already epoch milliseconds (now ~1.79e12)
            ms = int(value)
        elif value >= 1_000_000_000:  # epoch seconds (now ~1.79e9)
            ms = int(value * 1000)
        else:
            raise Fault(422, "schedule-time",
                        "执行时间须为 epoch 毫秒、epoch 秒或 ISO 8601 时间。")
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise Fault(422, "schedule-time", "执行时间不能为空。")
        if text.isdigit():
            return parse_run_at(int(text))
        try:
            if text.endswith(("Z", "z")):
                moment = datetime.fromisoformat(text[:-1] + "+00:00")
            else:
                moment = datetime.fromisoformat(text)
        except ValueError as exc:
            raise Fault(422, "schedule-time",
                        "执行时间须为 ISO 8601（例如 2026-12-11T00:00:00）或 epoch 毫秒。") from exc
        if moment.tzinfo is None:
            # A naive wall-clock time is expressed in the operator's local zone.
            moment = moment.astimezone()
        ms = int(moment.timestamp() * 1000)
    else:
        raise Fault(422, "schedule-time", "执行时间格式不合法。")
    if not MIN_RUN_AT_MS <= ms <= MAX_RUN_AT_MS:
        raise Fault(422, "schedule-time", "执行时间超出可排期范围（2000 至 2100 年）。")
    return ms


def format_time(ms):
    moment = datetime.fromtimestamp(ms / 1000).astimezone()
    return {"epoch_ms": ms,
            "iso": moment.isoformat(timespec="seconds"),
            "text": moment.strftime("%Y-%m-%d %H:%M:%S%z")}


def schedule_input(data):
    """Validate a create payload and return ``(Release, run_at_ms)``."""
    if not isinstance(data, dict):
        raise Fault(422, "schedule", "定时发布请求须为 JSON 对象。")
    run_value = next((data[key] for key in TIME_FIELDS if key in data), None)
    if run_value is None:
        raise Fault(422, "schedule-time", "定时发布须提供具体执行时间（run_at）。")
    run_at = parse_run_at(run_value)
    # Build the exact release envelope so parse_release owns batch validation.
    release = parse_release({"base": data.get("base"),
                             "request": data.get("request"),
                             "changes": data.get("changes")})
    return release, run_at


@dataclass
class ScheduleRecord:
    id: str
    request: str
    base: int
    run_at: int
    created_at: int
    changes: tuple
    digest: str
    count: int
    state: str = WAITING
    finished_at: int | None = None
    cancelled_at: int | None = None
    revision: int | None = None
    repeated: bool | None = None
    receipt: dict | None = None
    conflict: dict | None = None
    cancel: dict | None = None
    last_error: dict | None = None
    attempts: int = 0
    next_try_at: int = 0

    def release(self):
        return Release(self.request, self.base, self.changes)

    def to_doc(self):
        return {
            "id": self.id, "request": self.request, "base": self.base,
            "run_at": self.run_at, "created_at": self.created_at,
            "changes": [edit.wire() for edit in self.changes],
            "digest": self.digest, "count": self.count, "state": self.state,
            "finished_at": self.finished_at, "cancelled_at": self.cancelled_at,
            "revision": self.revision, "repeated": self.repeated,
            "receipt": self.receipt, "conflict": self.conflict, "cancel": self.cancel,
            "last_error": self.last_error, "attempts": self.attempts,
            "next_try_at": self.next_try_at,
        }

    @classmethod
    def from_doc(cls, doc):
        if not isinstance(doc, dict):
            raise ValueError("schedule record")
        release = parse_release({"base": doc.get("base"),
                                 "request": doc.get("request"),
                                 "changes": doc.get("changes")})
        state = doc.get("state", WAITING)
        if state not in STATES:
            raise ValueError("schedule state")
        for key in ("id", "request"):
            if not isinstance(doc.get(key), str) or not doc[key]:
                raise ValueError("schedule identity")
        for key in ("base", "run_at", "created_at"):
            if type(doc.get(key)) is not int:
                raise ValueError(f"schedule {key}")
        optional_ints = ("finished_at", "cancelled_at", "revision")
        for key in optional_ints:
            if doc.get(key) is not None and type(doc[key]) is not int:
                raise ValueError(f"schedule {key}")
        if doc.get("repeated") is not None and not isinstance(doc["repeated"], bool):
            raise ValueError("schedule repeated")
        return cls(
            id=doc["id"], request=doc["request"], base=doc["base"],
            run_at=doc["run_at"], created_at=doc["created_at"],
            changes=release.changes, digest=release.digest,
            count=len(release.changes), state=state,
            finished_at=doc.get("finished_at"), cancelled_at=doc.get("cancelled_at"),
            revision=doc.get("revision"), repeated=doc.get("repeated"),
            receipt=doc.get("receipt"), conflict=doc.get("conflict"),
            cancel=doc.get("cancel"), last_error=doc.get("last_error"),
            attempts=doc.get("attempts", 0) if type(doc.get("attempts", 0)) is int else 0,
            next_try_at=doc.get("next_try_at", 0) if type(doc.get("next_try_at", 0)) is int else 0,
        )

    def wire(self):
        clock = format_time(self.run_at)
        return {
            "id": self.id, "schedule_id": self.id,
            "state": self.state, "status": self.state,
            "run_at": self.run_at,
            "run_at_iso": clock["iso"], "run_at_text": clock["text"],
            "created_at": self.created_at,
            "base": self.base,
            "request": self.request,
            "digest": self.digest, "count": self.count,
            "changes": [edit.wire() for edit in self.changes],
            "finished_at": self.finished_at,
            "cancelled_at": self.cancelled_at,
            "revision": self.revision,
            "repeated": self.repeated,
            "receipt": self.receipt,
            "conflict": self.conflict,
            "cancel": self.cancel,
            "last_error": self.last_error,
            "attempts": self.attempts,
            "next_try_at": self.next_try_at,
        }


class ScheduleStore:
    """Checksummed atomic snapshot of all schedules in the volume directory."""

    def __init__(self, root):
        self.path = root / "cedar.schedules"

    def load(self):
        if not self.path.exists():
            return {}
        try:
            raw = bounded_read(self.path, SCHEDULE_BYTES)
            digest, payload = raw.split(b"\n", 1)
            if digest != fingerprint(payload).encode("ascii"):
                raise ValueError("schedule fingerprint")
            doc = decode(payload)
            if not isinstance(doc, dict) or doc.get("format") != FORMAT \
                    or not isinstance(doc.get("records"), list):
                raise ValueError("schedule document")
            records = {}
            requests = set()
            for item in doc["records"]:
                record = ScheduleRecord.from_doc(item)
                if record.id in records or record.request in requests:
                    raise ValueError("schedule identity collision")
                records[record.id] = record
                requests.add(record.request)
            return records
        except (KeyError, TypeError, ValueError, OSError, RecursionError, Fault) as exc:
            raise DamagedVolume("定时排期文件无法校验，拒绝在不确定状态下补发。") from exc

    def save(self, records):
        document = {"format": FORMAT, "records": [record.to_doc() for record in records]}
        payload = encode(document)
        atomic_file(self.path, fingerprint(payload).encode("ascii") + b"\n" + payload)


class Scheduler:
    """Owns the schedule collection and the due-time worker thread."""

    def __init__(self, volume, tick_seconds=0.05, clock=time.time):
        self.volume = volume
        self.store = ScheduleStore(volume.root)
        self.lock = threading.RLock()
        self.tick_seconds = tick_seconds
        self._clock = clock
        self.records = self.store.load()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="cedar-scheduler",
                                        daemon=True)

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    def _now_ms(self):
        return int(self._clock() * 1000)

    # -- queries -----------------------------------------------------------

    def _find_locked(self, key=None, request=None):
        if key is not None:
            record = self.records.get(str(key))
            if record is not None:
                return record
            for candidate in self.records.values():
                if candidate.id == key or candidate.request == key:
                    return candidate
        if request is not None:
            for candidate in self.records.values():
                if candidate.request == request:
                    return candidate
        return None

    def _by_request_locked(self, request):
        return self._find_locked(request=request)

    def get(self, key=None, request=None):
        with self.lock:
            record = self._find_locked(key=key, request=request)
            if record is None:
                raise Fault(404, "schedule", "找不到该定时发布。")
            return record.wire()

    def list(self, state=None, request=None):
        with self.lock:
            items = list(self.records.values())
            if state is not None:
                if state not in STATES:
                    raise Fault(422, "schedule-state", "未知的排期状态。")
                items = [record for record in items if record.state == state]
            if request is not None:
                items = [record for record in items if record.request == request]
            items.sort(key=lambda record: (record.run_at, record.created_at, record.id))
            return [record.wire() for record in items]

    def summary(self):
        now = self._now_ms()
        with self.lock:
            counts = {state: 0 for state in STATES}
            due = 0
            next_run_at = None
            for record in self.records.values():
                counts[record.state] += 1
                if record.state == WAITING:
                    if record.run_at <= now and record.next_try_at <= now:
                        due += 1
                    if next_run_at is None or record.run_at < next_run_at:
                        next_run_at = record.run_at
            return {"total": len(self.records), **counts,
                    "due": due, "next_run_at": next_run_at, "now": now}

    # -- mutations ---------------------------------------------------------

    def create(self, data):
        release, run_at = schedule_input(data)
        now = self._now_ms()
        with self.lock:
            existing = self._by_request_locked(release.request)
            if existing is not None:
                # Same batch request identity + same canonical content is a
                # retried submission (e.g. response lost before shutdown).
                if existing.digest == release.digest:
                    return existing.wire(), False
                raise Fault(409, "request-reused",
                            "这个请求标识已用于另一份内容不同的定时发布。",
                            schedule=existing.id, state=existing.state)
            schedule_id = "sch-" + secrets.token_hex(9)
            while schedule_id in self.records:
                schedule_id = "sch-" + secrets.token_hex(9)
            record = ScheduleRecord(
                id=schedule_id, request=release.request, base=release.base,
                run_at=run_at, created_at=now, changes=release.changes,
                digest=release.digest, count=len(release.changes),
                next_try_at=now if run_at <= now else 0)
            self.records[schedule_id] = record
            try:
                self._persist_locked()
            except OSError as exc:
                del self.records[schedule_id]
                raise Fault(503, "schedule-uncertain",
                            "定时排期未能耐久保存，请重试。") from exc
            self._wake.set()
            return record.wire(), True

    def cancel(self, data):
        key = None
        request = None
        for field in KEY_FIELDS:
            if data.get(field) is not None:
                key = str(data[field])
                break
        if data.get("request") is not None:
            request = str(data["request"])
        if key is None and request is None:
            raise Fault(422, "fields", "取消排期须提供排期标识 id 或发布请求标识 request。")
        now = self._now_ms()
        with self.lock:
            record = self._find_locked(key=key, request=request)
            if record is None:
                raise Fault(404, "schedule", "找不到要取消的定时发布。")
            previous = record.state
            if previous == WAITING:
                record.state = CANCELLED
                record.cancelled_at = now
                record.cancel = {"requested_at": now, "applied": True,
                                  "previous_state": previous}
                try:
                    self._persist_locked()
                except OSError as exc:
                    # The atomic document still contains the waiting record;
                    # roll the in-memory claim back so caller can retry.
                    record.state = WAITING
                    record.cancelled_at = None
                    record.cancel = None
                    raise Fault(503, "schedule-uncertain",
                                "取消状态未能持久化，请重试。") from exc
            else:
                # The due action and cancellation overlapped and a terminal
                # action won; record the audit fact and surface it to the page.
                record.cancel = {"requested_at": now, "applied": False,
                                 "previous_state": previous,
                                 "note": "排期已进入终态，取消未生效。"}
                self._persist_best_effort_locked()
            self._wake.set()
            return record.wire()

    # -- due processing ----------------------------------------------------

    def _persist_locked(self):
        self.store.save(self.records.values())

    def _persist_best_effort_locked(self):
        try:
            self._persist_locked()
        except OSError:
            log.exception("persisting schedule state failed")

    def _loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.sweep()
            except Exception:  # the worker must never die on one schedule
                log.exception("cedar schedule sweep failed")
            self._wake.wait(self.tick_seconds)

    def sweep(self):
        """Execute every due waiting schedule, in deterministic order."""
        now = self._now_ms()
        with self.lock:
            due = [record.id for record in self.records.values()
                   if record.state == WAITING
                   and record.run_at <= now
                   and record.next_try_at <= now]
            due.sort(key=lambda sid: (self.records[sid].run_at,
                                      self.records[sid].created_at, sid))
        for schedule_id in due:
            try:
                self.fire(schedule_id)
            except Exception:
                log.exception("cedar schedule %s execution failed", schedule_id)

    def _winner_locked(self, revision, exclude_id):
        winner = None
        for candidate in self.records.values():
            if candidate.state != EXECUTED or candidate.revision != revision:
                continue
            if candidate.id == exclude_id:
                continue
            if winner is None or (candidate.finished_at or 0) < (winner.finished_at or 0):
                winner = candidate
        if winner is None:
            return None
        return {"winner_id": winner.id, "winner_schedule": winner.id,
                "winner_request": winner.request, "winner_revision": winner.revision,
                "winner_finished_at": winner.finished_at}

    def _mark_conflict_locked(self, record, exc, now):
        current = exc.body.get("revision") if getattr(exc, "body", None) else None
        info = {"code": "stale-base" if exc.code == "stale" else exc.code,
                "message": exc.message, "at": now}
        if type(current) is int:
            info["current_revision"] = current
            winner = self._winner_locked(current, record.id)
            if winner:
                info.update(winner)
            else:
                receipt = self.volume.receipt_at(current)
                if receipt is not None:
                    info["produced_by_request"] = receipt.request
        record.state = CONFLICT
        record.finished_at = now
        record.conflict = info
        record.last_error = None

    def fire(self, schedule_id):
        """Attempt one schedule. Returns the resulting record wire-state object."""
        with self.lock:
            record = self.records.get(schedule_id)
            if record is None or record.state != WAITING:
                # Cancel or an earlier sweep already settled it.
                return record
            now = self._now_ms()
            try:
                receipt, repeated = self.volume.commit(record.release())
            except Fault as exc:
                if exc.code in ("stale", "request-reused"):
                    # The volume state decides against the original base or the
                    # request identity was consumed elsewhere: keep the batch.
                    self._mark_conflict_locked(record, exc, now)
                    self._persist_best_effort_locked()
                    return record
                # Uncertain/fenced/full: stay waiting with backoff; a restart
                # replays the WAL and this same request id reconciles safely.
                record.attempts += 1
                record.last_error = {"code": exc.code, "message": exc.message,
                                     "status": exc.status, "at": now}
                record.next_try_at = now + min(200 * (2 ** min(record.attempts - 1, 5)), 5000)
                return record
            except OSError as exc:  # defensive: volume wraps journal IO as Fault
                record.attempts += 1
                record.last_error = {"code": "io", "message": str(exc), "at": now}
                record.next_try_at = now + 1000
                return record

            record.state = EXECUTED
            record.finished_at = now
            record.revision = receipt["revision"]
            record.repeated = bool(repeated)
            record.receipt = dict(receipt)
            record.conflict = None
            record.last_error = None
            record.attempts = 0
            record.next_try_at = 0
            self._persist_best_effort_locked()
            log.info("schedule %s executed request=%s revision=%s repeated=%s",
                     record.id, record.request, record.revision, record.repeated)
            return record
