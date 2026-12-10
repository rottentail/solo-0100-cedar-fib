from .drill import parse_disabled
from .errors import Fault
from .forward import drill, match
from .limits import PROBE_LIMIT
from .prefix import address


def parse_inputs(body):
    if not {"left", "right", "addresses"} <= set(body) <= {"left", "right", "addresses", "disabled"}:
        raise Fault(422, "compare", "探查对照须指定左右视图及预查地址。")
    values = body["addresses"]
    if not isinstance(values, list) or not 1 <= len(values) <= PROBE_LIMIT:
        raise Fault(422, "compare-size", f"每次可对照 1 至 {PROBE_LIMIT} 个地址。")
    parsed = [address(item) for item in values]
    if len(set(parsed)) != len(parsed):
        raise Fault(422, "compare-repeat", "探查地址不可重复。")
    disabled = None
    if "disabled" in body:
        disabled = parse_disabled(body)
    return parsed, disabled


def disposition(before, after):
    result = "same"
    if (before or {}).get("outlet") != (after or {}).get("outlet"):
        result = "outlet"
    elif (before or {}).get("prefix") != (after or {}).get("prefix"):
        result = "coverage"
    return result


def compare(left, right, values, disabled=None):
    output = []
    for ip in values:
        if disabled is None:
            before, after = match(left, ip), match(right, ip)
            change = disposition(before, after)
        else:
            left_row, right_row = drill(left, ip, disabled), drill(right, ip, disabled)
            before, after = left_row, right_row
            change = disposition(left_row["match"], right_row["match"])
        output.append({"address": str(ip), "left": before, "right": after,
                       "change": change})
    result = {"left": left.revision, "right": right.revision, "probes": output}
    if disabled is not None:
        result["disabled"] = sorted(disabled)
    return result
