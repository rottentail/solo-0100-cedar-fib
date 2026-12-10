from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from .encoding import encode
from .errors import Fault
from .limits import BODY_BYTES, SEGMENT_BYTES
from .requests import json_object, query_values
from .webfiles import asset

API = "/cedar/v1/"


class Handler(BaseHTTPRequestHandler):
    server_version = "CedarFIB/1"
    sys_version = ""

    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def do_GET(self):
        self.handle_route("GET")

    def do_POST(self):
        self.handle_route("POST")

    def handle_route(self, method):
        try:
            target = urlsplit(self.path)
            if method == "GET" and not target.path.startswith(API):
                match = asset(target.path)
                if match:
                    self.respond(200, *match)
                    return
            if not target.path.startswith(API):
                raise Fault(404, "route", "找不到该页面。")
            operation = target.path.removeprefix(API)
            if method == "POST" and target.query:
                raise Fault(422, "query", "此操作的参数须随 JSON 请求体传入。")
            size = SEGMENT_BYTES + BODY_BYTES if operation == "verify-table" else BODY_BYTES
            data = query_values(target.query) if method == "GET" else json_object(self, size, operation)
            status, body = self.server.routes.handle_operation(method, operation, data)
            self.respond(status, "application/json; charset=utf-8", encode(body))
        except Fault as exc:
            self.respond(exc.status, "application/json; charset=utf-8", encode(exc.body))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:
            logging.exception("cedar request failed")
            self.respond(500, "application/json; charset=utf-8",
                         encode({"code": "internal", "message": "转发表服务出现内部错误。"}))

    def respond(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def log_message(self, fmt, *args):
        if self.server.access_log:
            super().log_message(fmt, *args)


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, routes, access_log=False):
        self.routes = routes
        self.access_log = access_log
        self.slots = BoundedSemaphore(32)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(b"HTTP/1.0 503 Busy\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()
