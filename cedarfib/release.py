from dataclasses import dataclass
import re

from .encoding import encode, fingerprint
from .errors import Fault
from .limits import EDIT_LIMIT
from .rules import Edit, read_edit

TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def valid_token(value):
    return isinstance(value, str) and bool(TOKEN.fullmatch(value))


@dataclass(frozen=True)
class Release:
    request: str
    base: int
    changes: tuple[Edit, ...]

    def wire(self):
        return {"request": self.request, "base": self.base,
                "changes": [edit.wire() for edit in self.changes]}

    @property
    def digest(self):
        return fingerprint(encode(self.wire()))


def parse_release(payload):
    if not isinstance(payload, dict) or set(payload) != {"base", "request", "changes"}:
        raise Fault(422, "release", "发布须提供 base、request 和 changes。")
    base, request, changes = payload["base"], payload["request"], payload["changes"]
    if type(base) is not int or base < 0 or not valid_token(request):
        raise Fault(422, "release", "发布代次或请求标识格式不合法。")
    if not isinstance(changes, list) or not 1 <= len(changes) <= EDIT_LIMIT:
        raise Fault(422, "size", f"每次发布应含 1 至 {EDIT_LIMIT} 条变更。")
    edits = sorted((read_edit(item) for item in changes), key=lambda edit: edit.prefix)
    if len({edit.prefix for edit in edits}) != len(edits):
        raise Fault(422, "duplicate", "同一次发布不能重复提交同一规范前缀。")
    return Release(request, base, tuple(edits))
