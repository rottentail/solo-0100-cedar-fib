from dataclasses import dataclass
import re

from .errors import Fault
from .prefix import Prefix, parse_prefix

OUTLET = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")


@dataclass(frozen=True)
class Edit:
    prefix: Prefix
    outlet: str | None

    def wire(self):
        return {"prefix": self.prefix.text, "outlet": self.outlet}


@dataclass(frozen=True)
class Version:
    revision: int
    outlet: str | None


def read_edit(item):
    if not isinstance(item, dict) or set(item) != {"prefix", "outlet"}:
        raise Fault(422, "rule", "每条变更须有前缀和出口，撤告时用 null。")
    outlet = item["outlet"]
    if outlet is not None and not valid_outlet(outlet):
        raise Fault(422, "outlet", "出口须以小写字母开头，可带数字和短横线，最多 32 字符。")
    return Edit(parse_prefix(item["prefix"]), outlet)


def valid_outlet(value):
    return isinstance(value, str) and bool(OUTLET.fullmatch(value))
