import socket
from urllib.parse import parse_qsl

from .encoding import decode
from .errors import Fault
from .exchange import transport_fault


def query_values(query):
    try:
        fields = parse_qsl(query, keep_blank_values=True, max_num_fields=8,
                           strict_parsing=True, errors="strict")
    except (ValueError, UnicodeError) as exc:
        raise Fault(400, "query", "查询参数格式不合法。") from exc
    values = dict(fields)
    if len(values) != len(fields):
        raise Fault(422, "query-repeat", "查询参数不能重复。")
    return values


class ShortBody(Exception):
    """Fewer bytes arrived than Content-Length declared."""


class MalformedBody(Exception):
    """All declared bytes arrived, but they are not a JSON object."""


def json_object(handler, limit, operation=None):
    lengths = handler.headers.get_all("Content-Length", [])
    if handler.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 10:
        raise Fault(400, "length", "请求体须有一个合法的 Content-Length。")
    count = int(lengths[0])
    if count > limit:
        raise Fault(413, "body-size", "请求体超过此操作的字节预算。")
    if handler.headers.get_content_type() != "application/json":
        raise Fault(415, "content-type", "请求体请使用 JSON。")
    try:
        data = handler.rfile.read(count)
        if len(data) != count:
            raise ShortBody()
        try:
            obj = decode(data)
        except (ValueError, RecursionError) as exc:
            raise MalformedBody() from exc
        if not isinstance(obj, dict):
            raise MalformedBody()
        return obj
    except socket.timeout as exc:
        if operation == "verify-table":
            raise transport_fault("等待请求字节超时，JSON 没有传完。") from exc
        raise Fault(408, "body-time", "等待请求字节超时。") from exc
    except ShortBody as exc:
        if operation == "verify-table":
            raise transport_fault("请求体字节少于声明的 Content-Length，JSON 没有传完。") from exc
        raise Fault(400, "json", "JSON 请求体不完整或格式不合法。") from exc
    except MalformedBody as exc:
        if operation == "verify-table":
            raise transport_fault("请求体已收齐，但无法解析为交付包；可能已损坏，或本身就是坏文件。",
                                  complete=True) from exc
        raise Fault(400, "json", "JSON 请求体不完整或格式不合法。") from exc
