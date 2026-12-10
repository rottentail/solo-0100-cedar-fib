"""点查入口：所有可见性判定都委托给 cedarfib.visibility。"""


def match(view, ip):
    rule = view.match(ip)
    if rule is None:
        return None
    return {"prefix": rule.prefix.text, "outlet": rule.outlet,
            "published": rule.revision}


def probe(view, ip):
    return {"address": str(ip), "revision": view.revision, "match": match(view, ip)}
