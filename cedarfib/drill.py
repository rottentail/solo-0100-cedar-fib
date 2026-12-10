from .errors import Fault
from .forward import drill
from .limits import DRILL_OUTLET_LIMIT, PROBE_LIMIT
from .prefix import address
from .rules import valid_outlet


def parse_addresses(body, key):
    values = body[key]
    if not isinstance(values, list) or not 1 <= len(values) <= PROBE_LIMIT:
        raise Fault(422, "drill-size", f"每次演练可探查 1 至 {PROBE_LIMIT} 个地址。")
    parsed = [address(item) for item in values]
    if len(set(parsed)) != len(parsed):
        raise Fault(422, "drill-repeat", "演练地址不可重复。")
    return parsed


def parse_disabled(body):
    values = body["disabled"]
    if not isinstance(values, list) or not len(values) <= DRILL_OUTLET_LIMIT:
        raise Fault(422, "drill-outlets", f"每次演练最多标记 {DRILL_OUTLET_LIMIT} 个停用出口。")
    if not all(valid_outlet(item) for item in values):
        raise Fault(422, "drill-outlets", "停用出口须是合法的小写出口标识。")
    disabled = frozenset(values)
    if len(disabled) != len(values):
        raise Fault(422, "drill-outlets", "停用出口不可重复。")
    return disabled


def parse_inputs(body):
    if not {"addresses", "disabled"} <= set(body):
        raise Fault(422, "drill", "演练须提供待探查地址和本次停用出口。")
    return parse_addresses(body, "addresses"), parse_disabled(body)


def run(view, values, disabled):
    return {"revision": view.revision, "disabled": sorted(disabled),
            "probes": [drill(view, ip, disabled) for ip in values]}
