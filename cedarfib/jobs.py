from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import perf_counter
import secrets

from .errors import Fault
from .limits import JOB_HISTORY


class Jobs:
    def __init__(self, volume):
        self.volume = volume
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cedar-maintenance")
        self.records = {}
        self.active = None

    def create(self, action):
        if action not in ("checkpoint", "compact"):
            raise Fault(422, "job-action", "请选择刷段或压实。")
        with self.lock:
            if self.active is not None:
                raise Fault(409, "job-active", "已有维护正在执行。", job=self.active)
            token = secrets.token_hex(9)
            self.records[token] = {"job": token, "action": action, "state": "queued"}
            self.active = token
            if len(self.records) > JOB_HISTORY:
                del self.records[next(iter(self.records))]
            self.pool.submit(self._run, token, action)
            return dict(self.records[token])

    def _run(self, token, action):
        started = perf_counter()
        with self.lock:
            self.records[token]["state"] = "running"
        try:
            result = {"state": "done", **self.volume.maintain(action)}
        except Fault as exc:
            result = {"state": "failed", "error": exc.body}
        except Exception:
            result = {"state": "failed", "error": {"code": "internal", "message": "后台维护出现内部错误。"}}
            raise
        finally:
            with self.lock:
                self.records[token].update(result, elapsed_ms=round((perf_counter() - started) * 1000, 3))
                self.active = None

    def get(self, token):
        with self.lock:
            if token not in self.records:
                raise Fault(404, "job", "找不到维护作业。")
            return dict(self.records[token])

    def close(self):
        self.pool.shutdown(wait=True)
