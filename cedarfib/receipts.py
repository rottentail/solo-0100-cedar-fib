from dataclasses import dataclass

from .errors import Fault


@dataclass(frozen=True)
class Receipt:
    revision: int
    request: str
    digest: str
    count: int

    def wire(self):
        return {"revision": self.revision, "request": self.request,
                "digest": self.digest, "count": self.count}


def issued(revision, release):
    return Receipt(revision, release.request, release.digest, len(release.changes))


def prior(receipts, release):
    receipt = receipts.get(release.request)
    if receipt and receipt.digest != release.digest:
        raise Fault(409, "request-reused", "这个请求标识已确认了其他内容。",
                    revision=receipt.revision)
    return receipt
