from .errors import Fault
from .forward import match
from .limits import PROBE_LIMIT
from .prefix import address


def parse_inputs(body):
    if set(body) != {"left", "right", "addresses"}:
        raise Fault(422, "compare", "探查对照须指定左右视图及预查地址。")
    values = body["addresses"]
    if not isinstance(values, list) or not 1 <= len(values) <= PROBE_LIMIT:
        raise Fault(422, "compare-size", f"每次可对照 1 至 {PROBE_LIMIT} 个地址。")
    parsed = [address(item) for item in values]
    if len(set(parsed)) != len(parsed):
        raise Fault(422, "compare-repeat", "探查地址不可重复。")
    return parsed


def compare(left, right, values):
    output = []
    for ip in values:
        before, after = match(left, ip), match(right, ip)
        disposition = "same"
        if (before or {}).get("outlet") != (after or {}).get("outlet"):
            disposition = "outlet"
        elif (before or {}).get("prefix") != (after or {}).get("prefix"):
            disposition = "coverage"
        output.append({"address": str(ip), "left": before, "right": after,
                       "change": disposition})
    return {"left": left.revision, "right": right.revision, "probes": output}
