"""One-shot transplant of an explicit prefix group from a pinned view."""
from .errors import Fault
from .limits import EDIT_LIMIT
from .prefix import Prefix, contains, parse_prefix
from .release import Release, valid_token
from .rules import Edit


def spans(source_value, target_value):
    source, target = parse_prefix(source_value), parse_prefix(target_value)
    if source.family != target.family:
        raise Fault(422, "transplant-family", "源网段与目标网段须属于同一地址族。")
    if source.bits != target.bits:
        raise Fault(422, "transplant-length", "源网段与目标网段的前缀长度须相等。")
    if source.network == target.network:
        raise Fault(422, "transplant-overlap", "源网段与目标网段相同或重叠。")
    return source, target


def mapping(view, source, target):
    """Explicit routes inside source, rebased onto target with offsets kept."""
    delta = target.network - source.network
    edits = []
    for prefix, version in sorted(view.merged().items()):
        if version.outlet is None or not contains(source, prefix):
            continue
        edits.append(Edit(Prefix(prefix.family, prefix.network + delta, prefix.bits), version.outlet))
    return edits


def plan(view, source, target):
    edits = mapping(view, source, target)
    if not edits:
        raise Fault(422, "transplant-empty", "源网段内没有显式规则可移植。")
    if len(edits) > EDIT_LIMIT:
        raise Fault(422, "transplant-size", f"映射编辑超过 {EDIT_LIMIT} 条上限，整批移植已在发布前拒绝。",
                    count=len(edits))
    return edits


def clashes(view, edits):
    """Live routes strictly inside a mapped prefix that would shadow its outlet."""
    mapped = {edit.prefix for edit in edits}
    hits = []
    for prefix, version in sorted(view.merged().items()):
        if version.outlet is None or prefix in mapped:
            continue
        for edit in edits:
            if edit.prefix.bits < prefix.bits and contains(edit.prefix, prefix):
                hits.append({"prefix": prefix.text, "outlet": version.outlet, "shadows": edit.prefix.text})
                break
    return hits


def ensure_clear(view, edits):
    hits = clashes(view, edits)
    if hits:
        raise Fault(409, "transplant-conflict",
                    "目标网段已存在更具体的规则，会盖住所移植的出口。", conflicts=hits)


def release_for(request, base, edits):
    if type(base) is not int or base < 0 or not valid_token(request):
        raise Fault(422, "release", "发布代次或请求标识格式不合法。")
    return Release(request, base, tuple(edits))
