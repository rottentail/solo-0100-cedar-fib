from . import comparison, drill, exchange, forward
from .errors import Fault
from .prefix import address
from .release import parse_release, valid_token


class Routes:
    def __init__(self, volume, jobs):
        self.volume, self.jobs = volume, jobs
        self.readers = {"state": self.state, "receipt": self.receipt,
                        "probe": self.probe, "table": self.table, "job": self.job}
        self.writers = {"publish": self.publish, "pin": self.pin, "unpin": self.unpin,
                        "compare": self.compare, "drill": self.drill,
                        "verify-table": self.verify, "maintain": self.maintain}

    def handle_operation(self, method, operation, data):
        fn = (self.readers if method == "GET" else self.writers).get(operation)
        if fn is None:
            if operation in self.readers or operation in self.writers:
                raise Fault(405, "method", "该操作不支持此请求方法。")
            raise Fault(404, "route", "找不到该转发表操作。")
        return fn(data)

    def state(self, data):
        self.fields(data)
        return 200, self.volume.inspect()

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
        values, disabled = comparison.parse_inputs(data)
        left, right = self.volume.pair(data["left"], data["right"])
        return 200, comparison.compare(left, right, values, disabled)

    def drill(self, data):
        self.fields(data, "addresses", "disabled", optional=("ticket",))
        values, disabled = drill.parse_inputs(data)
        return 200, drill.run(self.volume.view(data.get("ticket")), values, disabled)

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

    @staticmethod
    def fields(data, *required, optional=()):
        if not set(required) <= data.keys() <= set(required + optional):
            raise Fault(422, "fields", "操作参数缺失或含有未知字段。")
