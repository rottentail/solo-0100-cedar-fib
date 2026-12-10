from .prefix import ancestors


def match(view, ip):
    for prefix in ancestors(ip):
        version = view.version(prefix)
        if version is not None and version.outlet is not None:
            return {"prefix": prefix.text, "outlet": version.outlet, "published": version.revision}
    return None


def probe(view, ip):
    return {"address": str(ip), "revision": view.revision, "match": match(view, ip)}
