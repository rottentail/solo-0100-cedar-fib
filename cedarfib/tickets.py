import secrets

from .errors import Fault
from .limits import PIN_LIMIT


class Tickets:
    """Process-local holdings of immutable views, guarded by the volume mutex."""

    def __init__(self):
        self.active = {}

    def pin(self, view):
        if len(self.active) >= PIN_LIMIT:
            raise Fault(409, "pin-budget", "读票已达上限，请先释放一张。")
        token = secrets.token_urlsafe(18)
        self.active[token] = view
        return {"ticket": token, "revision": view.revision}

    def get(self, token):
        if not isinstance(token, str) or token not in self.active:
            raise Fault(404, "ticket", "找不到读票，可能已经释放或进程已重启。")
        return self.active[token]

    def release(self, token):
        self.get(token)
        del self.active[token]
