from threading import RLock
from time import perf_counter

from . import guards, maintenance, manifest
from .errors import Fault
from .journal import Journal
from .owner import VolumeOwner
from .receipts import issued, prior
from .replay import recover
from .rules import Version
from .tickets import Tickets
from .visibility import ReadView


class Volume:
    def __init__(self, path):
        started = perf_counter()
        self.owner = VolumeOwner(path)
        self.root = self.owner.root
        self.mutex = RLock()
        self.maintenance = RLock()
        self.fenced = False
        try:
            self.manifest = manifest.load(self.root)
            self.journal = Journal(self.root)
            restored = recover(self.root, self.manifest, self.journal)
            self.revision = restored.revision
            self.layers = restored.layers
            self.active = restored.active
            self.receipts = restored.receipts
            self.tickets = Tickets()
            removed = maintenance.collect(self.root, self.layers)
            self.restart = {"revision": restored.revision, "replayed": restored.recovered,
                            "discarded_bytes": restored.discarded, "orphan_runs": removed,
                            "elapsed_ms": round((perf_counter() - started) * 1000, 3)}
        except BaseException:
            self.owner.close()
            raise

    def close(self):
        self.owner.close()

    def ensure_writable(self):
        if self.fenced:
            raise Fault(503, "fenced", "卷的持久化状态不确定，请核对介质后重启。")

    def commit(self, release):
        with self.mutex:
            existing = prior(self.receipts, release)
            if existing:
                return existing.wire(), True, None
            self.ensure_writable()
            if release.base != self.revision:
                raise Fault(409, "stale", "基准代次已改变，请重新观察现行出口。",
                            revision=self.revision)
            # The protection gate is a pure simulation over the baseline and
            # the whole batch.  A rejection raises before any state, journal
            # or receipt mutation, so the batch leaves no generation/frame.
            guard_info = guards.check_batch(release, self.revision, self.active, self.layers) \
                if release.guards else None
            revision = self.revision + 1
            active = dict(self.active)
            for edit in release.changes:
                active[edit.prefix] = Version(revision, edit.outlet)
            receipt = issued(revision, release)
            try:
                self.journal.append(revision, release)
            except OSError as exc:
                self.fenced = True
                raise Fault(503, "write-uncertain", "发布写入结果不确定，重启后用原标识核对。") from exc
            self.active = active
            self.revision = revision
            self.receipts[release.request] = receipt
            return receipt.wire(), False, guard_info

    def receipt(self, token):
        with self.mutex:
            if token not in self.receipts:
                raise Fault(404, "receipt", "找不到已确认的发布。")
            return self.receipts[token].wire()

    def view(self, ticket=None):
        with self.mutex:
            if ticket is not None:
                return self.tickets.get(ticket)
            return ReadView(self.revision, self.active, self.layers)

    def pair(self, left, right):
        with self.mutex:
            return self.view(left), self.view(right)

    def pin(self):
        with self.mutex:
            return self.tickets.pin(self.view())

    def unpin(self, ticket):
        with self.mutex:
            self.tickets.release(ticket)

    def inspect(self):
        with self.mutex:
            wal = self.journal.path
            return {"volume": self.manifest.identity, "revision": self.revision,
                    "through": self.manifest.through, "generation": self.manifest.generation,
                    "active": len(self.active), "pins": len(self.tickets.active),
                    "receipts": len(self.receipts), "wal_bytes": wal.stat().st_size if wal.exists() else 0,
                    "layers": [{**vars(layer.ref), "entries": len(layer.entries), "bytes": layer.size}
                               for layer in self.layers],
                    "writable": not self.fenced, "restart": self.restart}

    def maintain(self, action):
        with self.maintenance:
            with self.mutex:
                self.ensure_writable()
                plan = maintenance.Plan(action, self.revision, self.active, self.layers)
            operation = maintenance.checkpoint if action == "checkpoint" else maintenance.compact
            try:
                new = operation(self.root, plan)
                if new is None:
                    return {"changed": False, "through": self.manifest.through, "removed": 0}
                return self._install(plan, new)
            except OSError as exc:
                with self.mutex:
                    self.fenced = True
                raise Fault(503, "maintenance-uncertain", "维护写入结果不确定，请核对介质后重启。") from exc

    def _install(self, plan, new):
        with self.mutex:
            self.ensure_writable()
            if plan.action == "checkpoint":
                layers = (*plan.layers, new)
                active = {prefix: version for prefix, version in self.active.items()
                          if version.revision > plan.through}
            else:
                layers, active = (new,), self.active
            installed = self.manifest.install(self.root, new.ref.through,
                                              (layer.ref for layer in layers))
            self.manifest, self.layers, self.active = installed, layers, active
        removed = maintenance.collect(self.root, layers)
        return {"changed": True, "through": installed.through, "removed": removed}
