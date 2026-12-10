from .encoding import encode, fingerprint
from .errors import Fault
from .limits import ROW_DIAGNOSTICS, SEGMENT_BYTES
from .prefix import parse_prefix
from .rules import OUTLET

FORMAT = "cedar-table-1"
PACKAGE_FIELDS = frozenset({"table", "sha256"})
TABLE_FIELDS = frozenset({"format", "volume", "revision", "routes"})
ROW_FIELDS = frozenset({"prefix", "outlet", "published"})
VALUE_LIMIT = 96
DIGEST_SCOPE = (
    "sha256 由随包提交的摘要与 table 的规范 JSON 重编码（成员排序、无空白）逐字比较得到；"
    "它只证实 table 对象的内容与该包自称的摘要一致，即一个自洽校验和。"
    "它不证实收到的原始字节与对方原件逐字节相同，也不证实表来自某个可核对的卷或代次；"
    "行的规范化、顺序与发布代次是否合法，只有核验通过才成立。"
)
RESEND_REMEDY = (
    "摘要与内容不一致，说明收到的文件在传输中损坏或被改动；"
    "请让对方重传原始交付文件，补传或转存原文件即可，不要重做交付。"
)
RESEND_THEN_REDO_REMEDY = (
    "摘要与内容不一致，先请对方重传原始交付文件以排除传输损坏；"
    "重传后若摘要一致而下列行级诊断仍在，再让交付方按诊断重做该代次。"
)
REDO_REMEDY = (
    "摘要与内容一致或无法建立对应，但表结构或行内容违反交付契约；"
    "请交付方按诊断重新生成该代次并交付，补传字节不会修正这些问题。"
)
UNREADABLE_REMEDY = "交付包无法按契约读取，请交付方重新生成该代次并交付。"
TRANSPORT_REMEDY = (
    "请求体在传输中断，JSON 没有传完；本次没有核验任何内容，也没有验收通过。"
    "请让对方重传完整原始交付文件。"
)
COMPLETE_BUT_UNREADABLE_REMEDY = (
    "请求体已全部收齐，但不是一个可读的交付包，所以没有核验任何行、也没有验收通过；"
    "请交付方重新生成并交付该代次。"
)


def _text(value):
    """Deterministic, bounded rendering used in diagnostics."""
    if isinstance(value, str):
        return value if len(value) <= VALUE_LIMIT else value[:VALUE_LIMIT - 3] + "..."
    if isinstance(value, bool) or value is None:
        return "null" if value is None else ("true" if value else "false")
    if type(value) is int:
        return str(value)
    return type(value).__name__


def _members_detail(keys, required):
    missing = sorted(required - keys)
    extra = sorted(keys - required)
    parts = []
    if missing:
        parts.append("缺少 " + "、".join(missing))
    if extra:
        parts.append("多出 " + "、".join(extra))
    return "；".join(parts) + "。"


def freeze(identity, view):
    body = {"format": FORMAT, "volume": identity, "revision": view.revision,
            "routes": [{"prefix": prefix.text, "outlet": version.outlet,
                        "published": version.revision} for prefix, version in view.table()]}
    return {"table": body, "sha256": fingerprint(encode(body))}


def _digest(claimed, computed):
    matches = None if claimed is None or computed is None else claimed == computed
    return {"claimed": claimed, "computed": computed, "matches": matches, "scope": DIGEST_SCOPE}


def _examine(package):
    """Purely audit a delivered package; no volume, ticket or job is consulted.

    The report is a deterministic function of the submitted value, so the same
    input always yields the same row locations and the same ordering even while
    publishes, compactions or restarts run concurrently.
    """
    errors, diagnostics = [], []
    seen, frontier, frontier_row = {}, None, None
    total_problems = affected_rows = rows_total = 0
    computed = claimed = None
    table, routes, revision_ok = None, None, False

    def package_error(kind, field, detail):
        errors.append({"scope": "package", "kind": kind, "field": field, "detail": detail})

    def table_error(kind, field, detail):
        errors.append({"scope": "table", "kind": kind, "field": field, "detail": detail})

    if not isinstance(package, dict):
        package_error("package-not-object", None, "交付包须是 JSON 对象。")
    else:
        if set(package) != set(PACKAGE_FIELDS):
            package_error("package-fields", None,
                          _members_detail(set(package), PACKAGE_FIELDS))
        raw_claim = package.get("sha256")
        if "sha256" in package:
            if (isinstance(raw_claim, str) and len(raw_claim) == 64
                    and all(character in "0123456789abcdef" for character in raw_claim)):
                claimed = raw_claim
            else:
                package_error("sha-format", "sha256",
                              "sha256 须是小写十六进制的 64 字符摘要。")
        table = package.get("table")
        if not isinstance(table, dict):
            table_error("table-not-object", "table", "table 须是 JSON 对象。")
        else:
            payload = None
            try:
                payload = encode(table)
            except (TypeError, ValueError, RecursionError):
                table_error("table-unencodable", None, "table 无法按规范 JSON 重编码。")
            if payload is not None:
                computed = fingerprint(payload)
                if len(payload) > SEGMENT_BYTES:
                    table_error("table-too-large", None,
                                f"规范编码为 {len(payload)} 字节，超过单表 {SEGMENT_BYTES} 字节上限。")
            if set(table) != set(TABLE_FIELDS):
                table_error("table-fields", None, _members_detail(set(table), TABLE_FIELDS))
            if "format" in table and table["format"] != FORMAT:
                table_error("format", "format", f"格式须为 {FORMAT}。")
            if "volume" in table and not isinstance(table["volume"], str):
                table_error("volume", "volume", "volume 须是字符串。")
            revision = table.get("revision")
            revision_ok = type(revision) is int and revision >= 0
            if not revision_ok and "revision" in table:
                table_error("revision", "revision", "revision 须是大于等于零的整数。")
            routes = table.get("routes")
            if not isinstance(routes, list):
                table_error("routes", "routes", "routes 须是数组。")
                routes = None

    if isinstance(routes, list):
        for index, row in enumerate(routes):
            rows_total += 1
            local = []

            def problem(field, kind, detail, duplicate_of=None):
                local.append({"scope": "row", "row": index + 1, "index": index,
                              "prefix": _text(row.get("prefix")) if isinstance(row, dict) else None,
                              "field": field, "kind": kind, "detail": detail,
                              **({"duplicate_of": duplicate_of} if duplicate_of is not None else {})})

            parsed = None
            if not isinstance(row, dict):
                problem(None, "row-not-object", "该行须是 JSON 对象。")
            else:
                if set(row) != set(ROW_FIELDS):
                    problem(None, "row-fields", _members_detail(set(row), ROW_FIELDS))
                if "prefix" in row:
                    raw = row["prefix"]
                    if not isinstance(raw, str):
                        problem("prefix", "prefix-type", "前缀须是字符串。")
                    else:
                        try:
                            parsed = parse_prefix(raw)
                        except Fault as exc:
                            problem("prefix", "prefix-syntax", f"{exc}（收到 {_text(raw)}）")
                        else:
                            if parsed.text != raw:
                                problem("prefix", "prefix-canonical",
                                        f"规范写法是 {parsed.text}，收到 {_text(raw)}。")
                if "outlet" in row:
                    outlet = row["outlet"]
                    if outlet is None:
                        problem("outlet", "outlet-withdrawn", "交付表只保存可见条目，出口不能为 null。")
                    elif not isinstance(outlet, str) or not OUTLET.fullmatch(outlet):
                        problem("outlet", "outlet-format", f"收到 {_text(outlet)}，出口须是小写标识。")
                if "published" in row:
                    published = row["published"]
                    if type(published) is not int:
                        problem("published", "published-type", "发布代次须是整数。")
                    elif published < 1:
                        problem("published", "published-range", f"发布代次 {published} 小于 1。")
                    elif revision_ok and published > table["revision"]:
                        problem("published", "published-ahead",
                                f"发布代次 {published} 晚于表代次 {table['revision']}。")
            if parsed is not None:
                if parsed in seen:
                    problem("prefix", "duplicate-prefix",
                            f"与第 {seen[parsed] + 1} 行（{parsed.text}）重复。", seen[parsed] + 1)
                elif frontier is not None and parsed < frontier:
                    problem("prefix", "order",
                            f"按规范顺序应排在第 {frontier_row + 1} 行（{frontier.text}）之前。")
                seen.setdefault(parsed, index)
                if frontier is None or parsed > frontier:
                    frontier, frontier_row = parsed, index
            if local:
                affected_rows += 1
            total_problems += len(local)
            for item in local:
                if len(diagnostics) < ROW_DIAGNOSTICS:
                    diagnostics.append(item)

    digest = _digest(claimed, computed)
    readable = isinstance(table, dict) and isinstance(routes, list)
    stages = []
    if digest["matches"] is False:
        stages.append("transport")
    if any(error["scope"] == "package" for error in errors):
        stages.append("package")
    if any(error["scope"] == "table" for error in errors):
        stages.append("table")
    if diagnostics:
        stages.append("rows")
    valid = not errors and not diagnostics and digest["matches"] is True
    return {"valid": valid, "errors": errors, "digest": digest, "diagnostics": diagnostics,
            "diagnostic_summary": {"limit": ROW_DIAGNOSTICS, "returned": len(diagnostics),
                                   "total": total_problems, "omitted": total_problems - len(diagnostics),
                                   "rows_total": rows_total, "rows_affected": affected_rows,
                                   "truncated": total_problems > len(diagnostics)},
            "stages": stages, "table": table, "readable": readable}


def verify(package):
    report = _examine(package)
    if report["valid"]:
        table = report["table"]
        return {"valid": True, "volume": table["volume"], "revision": table["revision"],
                "routes": len(table["routes"]), "sha256": report["digest"]["claimed"]}
    stages = report["stages"]
    action = "resend" if "transport" in stages else "redo"
    if action == "resend":
        remedy = RESEND_THEN_REDO_REMEDY if ("table" in stages or "rows" in stages) else RESEND_REMEDY
    elif not report["readable"]:
        remedy = UNREADABLE_REMEDY
    else:
        remedy = REDO_REMEDY
    raise Fault(422, "bad-table", "交付表未通过核验；请按 action、stages 与行级诊断分诊。",
                valid=False, verdict="rejected", action=action, stages=stages, remedy=remedy,
                digest=report["digest"], errors=report["errors"],
                diagnostics=report["diagnostics"], diagnostic_summary=report["diagnostic_summary"])


def transport_fault(detail, complete=False):
    """Failure for a request whose JSON body never finished arriving."""
    action = "redo" if complete else "resend"
    remedy = COMPLETE_BUT_UNREADABLE_REMEDY if complete else TRANSPORT_REMEDY
    return Fault(400, "json",
                 "交付表请求体已收齐但无法解析。" if complete else
                 "交付表请求体不完整，JSON 没有传完；本次没有核验任何内容。",
                 valid=False, verdict="rejected", action=action, stages=["transport"],
                 remedy=remedy, digest=_digest(None, None), errors=[], diagnostics=[],
                 diagnostic_summary={"limit": ROW_DIAGNOSTICS, "returned": 0, "total": 0,
                                     "omitted": 0, "rows_total": 0, "rows_affected": 0,
                                     "truncated": False})
