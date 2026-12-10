from ipaddress import IPv4Address, IPv6Address

from .errors import Fault
from .prefix import address, parse_prefix

RANGE_LIMIT = 8
_TERMINAL = 2


class _Trie:
    """Longest-prefix lookup over one read view, keyed by numeric address."""

    __slots__ = ("root", "width", "family")

    def __init__(self, family, rows):
        self.root = {}
        self.family = family
        self.width = 32 if family == 4 else 128
        for prefix, version in rows:
            node = self.root
            value = prefix.network
            for shift in range(self.width - 1, self.width - prefix.bits - 1, -1):
                node = node.setdefault((value >> shift) & 1, {})
            node[_TERMINAL] = (prefix, version)

    def match(self, value):
        """Longest live prefix; tombstones are skipped, never selected.

        Descent always continues past a tombstone so a longer live descendant
        still wins, mirroring forward.match's ancestor fallback.
        """
        node = self.root
        best = None
        found = node.get(_TERMINAL)
        if found is not None and found[1].outlet is not None:
            best = found
        for shift in range(self.width - 1, -1, -1):
            node = node.get((value >> shift) & 1)
            if node is None:
                break
            found = node.get(_TERMINAL)
            if found is not None and found[1].outlet is not None:
                best = found
        return best

    def edges(self):
        """Yield numeric (start, end_exclusive) of every installed prefix.

        Nested prefixes still emit their own edges even when an ancestor node
        is terminal, because their boundary changes the longest match beneath.
        """

        def walk(node, value, depth):
            if _TERMINAL in node:
                yield value, value + (1 << (self.width - depth))
            for bit in (0, 1):
                child = node.get(bit)
                if child is not None:
                    yield from walk(child, value | (bit << (self.width - depth - 1)), depth + 1)

        yield from walk(self.root, 0, 0)


class _Index:
    """One longest-prefix trie per family over a view, including tombstones."""

    def __init__(self, view):
        grouped = {}
        for prefix, version in view.merged().items():
            grouped.setdefault(prefix.family, []).append((prefix, version))
        self.tries = {family: _Trie(family, rows) for family, rows in grouped.items()}

    def fact(self, family, value):
        trie = self.tries.get(family)
        if trie is None:
            return None
        found = trie.match(value)
        if found is None:
            return None
        prefix, version = found
        return {"prefix": prefix.text, "outlet": version.outlet, "published": version.revision}


def parse_scope(body):
    if set(body) != {"left", "right", "ranges"}:
        raise Fault(422, "impact", "影响范围须指定左右视图及核查范围。")
    if not isinstance(body["ranges"], list) or not 1 <= len(body["ranges"]) <= RANGE_LIMIT:
        raise Fault(422, "impact-size", f"每次可核查 1 至 {RANGE_LIMIT} 段范围。")
    scopes = [_read_scope(item) for item in body["ranges"]]
    if len(set(scopes)) != len(scopes):
        raise Fault(422, "impact-repeat", "核查范围不可重复。")
    return scopes


def _read_scope(item):
    if isinstance(item, str):
        item = {"prefix": item}
    if not isinstance(item, dict):
        raise Fault(422, "impact-range", "每段范围须是前缀字符串或起止地址对象。")
    if set(item) == {"prefix"}:
        prefix = parse_prefix(item["prefix"])
        width = 32 if prefix.family == 4 else 128
        return prefix.family, prefix.network, prefix.network + (1 << (width - prefix.bits)) - 1
    if set(item) == {"start", "end"}:
        first, last = address(item["start"]), address(item["end"])
        if first.version != last.version:
            raise Fault(422, "impact-range", "起止地址须属于同一地址族。")
        lo, hi = int(first), int(last)
        if lo > hi:
            raise Fault(422, "impact-range", "起始地址不能晚于结束地址。")
        return first.version, lo, hi
    raise Fault(422, "impact-range", "范围请用 prefix，或 start 与 end 两个字段表示。")


def sweep(left, right, scopes):
    left_index, right_index = _Index(left), _Index(right)
    output = []
    for family, lo, hi in scopes:
        marks = _marks(family, lo, hi, left_index, right_index)
        segments, previous = [], None
        cursor = lo
        for mark in marks[1:]:
            end = min(mark - 1, hi)
            if cursor <= end:
                before = left_index.fact(family, cursor)
                after = right_index.fact(family, cursor)
                change = _classify(before, after)
                if change is not None:
                    record = _segment(family, cursor, end, before, after, change)
                    if previous is not None and _same_fact(previous, record):
                        previous["end"] = record["end"]
                        previous["addresses"] += record["addresses"]
                    else:
                        segments.append(record)
                        previous = record
                else:
                    previous = None
            cursor = mark
        output.append({"family": family, "start": _text(family, lo), "end": _text(family, hi),
                       "segments": segments})
    return {"left": left.revision, "right": right.revision, "scopes": output}


def _marks(family, lo, hi, *indexes):
    edges = {lo, hi + 1}
    for index in indexes:
        trie = index.tries.get(family)
        if trie is None:
            continue
        for start, end_exclusive in trie.edges():
            if lo < start <= hi:
                edges.add(start)
            if lo < end_exclusive <= hi:
                edges.add(end_exclusive)
    return sorted(edges)


def _classify(before, after):
    if before == after:
        return None
    if before is None:
        return "appeared"
    if after is None:
        return "withdrawn"
    if before["outlet"] != after["outlet"]:
        return "outlet"
    if before["prefix"] != after["prefix"]:
        return "coverage"
    return None


def _same_fact(previous, record):
    """Two runs join only when both sides keep the same prefix and outlet."""
    return (record["change"] == previous["change"]
            and _key(record["left"]) == _key(previous["left"])
            and _key(record["right"]) == _key(previous["right"]))


def _key(fact):
    return None if fact is None else (fact["prefix"], fact["outlet"])


def _segment(family, lo, hi, before, after, change):
    return {"start": _text(family, lo), "end": _text(family, hi),
            "addresses": hi - lo + 1, "left": before, "right": after, "change": change}


def _text(family, value):
    return str(IPv4Address(value) if family == 4 else IPv6Address(value))
