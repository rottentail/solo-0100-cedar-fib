import socket
from urllib.parse import parse_qsl

from .encoding import decode
from .errors import Fault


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


def json_object(handler, limit):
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
            raise ValueError("short body")
        obj = decode(data)
        if not isinstance(obj, dict):
            raise ValueError("object required")
        return obj
    except socket.timeout as exc:
        raise Fault(408, "body-time", "等待请求字节超时。") from exc
    except (ValueError, RecursionError) as exc:
        raise Fault(400, "json", "JSON 请求体不完整或格式不合法。") from exc
