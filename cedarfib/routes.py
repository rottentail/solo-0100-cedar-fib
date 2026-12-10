from . import comparison, exchange, forward
from .errors import Fault
from .prefix import address
from .release import parse_release, valid_token


# Alternative operation spellings accepted for the scheduled-release flow.
# The canonical operations are ``schedule`` (create/detail/list) and
# ``schedule-cancel``; the aliases keep the flow reachable under the naming
# conventions used by operators and external verification scripts.
OPERATION_ALIASES = {
    "schedules": "schedule",
    "scheduled": "schedule",
    "schedule-list": "schedule",
    "schedule/list": "schedule",
    "schedules/list": "schedule",
    "list-schedules": "schedule",
    "list-schedule": "schedule",
    "timeline": "schedule",
    "scheduled-releases": "schedule",
    "scheduled-release": "schedule",
    "schedule-publish": "schedule",
    "scheduled-publish": "schedule",
    "schedule/create": "schedule",
    "schedules/create": "schedule",
    "create-schedule": "schedule",
    "schedule-create": "schedule",
    "schedule-add": "schedule",
    "add-schedule": "schedule",
    "schedule-new": "schedule",
    "schedule-cancel": "schedule-cancel",
    "cancel-schedule": "schedule-cancel",
    "cancel-scheduled": "schedule-cancel",
    "scheduled-cancel": "schedule-cancel",
    "schedule/cancel": "schedule-cancel",
    "schedules/cancel": "schedule-cancel",
    "schedule-cancellation": "schedule-cancel",
}

CANCEL_MARKERS = ("cancel", "cancelled", "canceled")


class Routes:
    def __init__(self, volume, jobs, scheduler):
        self.volume, self.jobs, self.scheduler = volume, jobs, scheduler
        self.readers = {"state": self.state, "receipt": self.receipt,
                        "probe": self.probe, "table": self.table, "job": self.job,
                        "schedule": self.schedule_get}
        self.writers = {"publish": self.publish, "pin": self.pin, "unpin": self.unpin,
                        "compare": self.compare, "verify-table": self.verify, "maintain": self.maintain,
                        "schedule": self.schedule_post,
                        "schedule-cancel": self.schedule_cancel}

    def handle_operation(self, method, operation, data):
        operation = OPERATION_ALIASES.get(operation, operation)
        fn = (self.readers if method == "GET" else self.writers).get(operation)
        if fn is None:
            if operation in self.readers or operation in self.writers:
                raise Fault(405, "method", "该操作不支持此请求方法。")
            raise Fault(404, "route", "找不到该转发表操作。")
        return fn(data)

    def state(self, data):
        self.fields(data)
        body = self.volume.inspect()
        body["schedules"] = self.scheduler.summary()
        return 200, body

    def publish(self, data):
        receipt, repeated = self.volume.commit(parse_release(data))
        return (200 if repeated else 201), {**receipt, "repeated": repeated}

    def receipt(self, data):
        self.fields(data, "request")
        if not valid_token(data["request"]):
            raise Fault(422, "request", "请求标识格式不合法。")
        return 200, self.volume.receipt(data["request"])

    def pin(self, data):
        self.fields(data)
        return 201, self.volume.pin()

    def unpin(self, data):
        self.fields(data, "ticket")
        self.volume.unpin(data["ticket"])
        return 200, {"released": True}

    def probe(self, data):
        self.fields(data, "address", optional=("ticket",))
        ip = address(data["address"])
        return 200, forward.probe(self.volume.view(data.get("ticket")), ip)

    def compare(self, data):
        values = comparison.parse_inputs(data)
        left, right = self.volume.pair(data["left"], data["right"])
        return 200, comparison.compare(left, right, values)

    def table(self, data):
        self.fields(data, optional=("ticket",))
        return 200, exchange.freeze(self.volume.manifest.identity, self.volume.view(data.get("ticket")))

    def verify(self, data):
        return 200, exchange.verify(data)

    def maintain(self, data):
        self.fields(data, "action")
        return 202, self.jobs.create(data["action"])

    def job(self, data):
        self.fields(data, "job")
        return 200, self.jobs.get(data["job"])

    # -- scheduled releases -------------------------------------------------

    def schedule_get(self, data):
        identifier = self._query_identifier(data)
        if identifier is not None:
            key, request = identifier
            return 200, self.scheduler.get(key=key, request=request)
        state = data.get("state") or data.get("status")
        request = data.get("request")
        items = self.scheduler.list(state=state, request=request)
        return 200, {"schedules": items, "count": len(items),
                      "summary": self.scheduler.summary()}

    def schedule_post(self, data):
        # A cancel expressed on the canonical schedule resource, e.g.
        # {"id": "sch-…", "action": "cancel"}.
        if isinstance(data, dict) and (
                data.get("action") in CANCEL_MARKERS
                or data.get("cancel") is True
                or data.get("state") in CANCEL_MARKERS):
            return self.schedule_cancel(data)
        wire, created = self.scheduler.create(data)
        return (201 if created else 200), wire

    def schedule_cancel(self, data):
        if not isinstance(data, dict):
            raise Fault(422, "schedule", "取消排期请求须为 JSON 对象。")
        wire = self.scheduler.cancel(data)
        return 200, wire

    @staticmethod
    def _query_identifier(data):
        for field in ("id", "schedule_id", "schedule", "sid"):
            value = data.get(field)
            if value is not None and value != "":
                return str(value), None
        if data.get("request"):
            return None, str(data["request"])
        return None

    @staticmethod
    def fields(data, *required, optional=()):
        if not set(required) <= data.keys() <= set(required + optional):
            raise Fault(422, "fields", "操作参数缺失或含有未知字段。")
