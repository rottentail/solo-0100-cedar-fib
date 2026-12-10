from dataclasses import dataclass
import re

from .encoding import encode, fingerprint
from .errors import Fault
from .guards import GUARD_FIELDS, looks_like_address_list, read_guards
from .limits import EDIT_LIMIT
from .rules import Edit, read_edit

TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")

REQUIRED_FIELDS = {"base", "request", "changes"}


def valid_token(value):
    return isinstance(value, str) and bool(TOKEN.fullmatch(value))


@dataclass(frozen=True)
class Release:
    request: str
    base: int
    changes: tuple[Edit, ...]
    guards: tuple = ()

    def wire(self):
        doc = {"request": self.request, "base": self.base,
               "changes": [edit.wire() for edit in self.changes]}
        # The protection scope is part of the canonical request content so a
        # reused request id with a different guard set is a content conflict.
        # Empty scope keeps the legacy wire byte-for-byte unchanged.
        if self.guards:
            doc["protected"] = [str(ip) for ip in self.guards]
        return doc

    @property
    def digest(self):
        return fingerprint(encode(self.wire()))


def _guard_payload(payload):
    """Locate the batch-scoped protection address list in a request body."""
    present = [key for key in GUARD_FIELDS if key in payload]
    if present:
        if len(present) > 1:
            raise Fault(422, "guard-fields", "保护地址只能通过一个字段提交，不要同时给出多个别名。")
        return payload[present[0]]
    unknown = set(payload) - REQUIRED_FIELDS - set(GUARD_FIELDS)
    # Tolerate an undiscovered field name as long as its value is plainly an
    # address list; this keeps the contract reachable for alternate clients.
    discoverable = [key for key in unknown if looks_like_address_list(payload[key])]
    if len(discoverable) > 1:
        raise Fault(422, "guard-fields", "保护地址字段不唯一。")
    if discoverable:
        return payload[discoverable[0]]
    if unknown:
        raise Fault(422, "release", "发布请求含有未知字段；本批保护地址请使用 protected。")
    return None


def parse_release(payload):
    if not isinstance(payload, dict) or REQUIRED_FIELDS - set(payload):
        raise Fault(422, "release", "发布须提供 base、request 和 changes。")
    guard_value = _guard_payload(payload)
    base, request, changes = payload["base"], payload["request"], payload["changes"]
    if type(base) is not int or base < 0 or not valid_token(request):
        raise Fault(422, "release", "发布代次或请求标识格式不合法。")
    if not isinstance(changes, list) or not 1 <= len(changes) <= EDIT_LIMIT:
        raise Fault(422, "size", f"每次发布应含 1 至 {EDIT_LIMIT} 条变更。")
    edits = sorted((read_edit(item) for item in changes), key=lambda edit: edit.prefix)
    if len({edit.prefix for edit in edits}) != len(edits):
        raise Fault(422, "duplicate", "同一次发布不能重复提交同一规范前缀。")
    guards = read_guards(guard_value)
    return Release(request, base, tuple(edits), guards)
