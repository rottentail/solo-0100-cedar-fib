from .encoding import encode, fingerprint
from .errors import Fault
from .limits import SEGMENT_BYTES
from .rules import read_edit

FORMAT = "cedar-table-1"


def freeze(identity, view):
    body = {"format": FORMAT, "volume": identity, "revision": view.revision,
            "routes": [{"prefix": prefix.text, "outlet": version.outlet,
                        "published": version.revision} for prefix, version in view.table()]}
    return {"table": body, "sha256": fingerprint(encode(body))}


def verify(package):
    try:
        table, sha = package["table"], package["sha256"]
        payload = encode(table)
        if len(payload) > SEGMENT_BYTES or fingerprint(payload) != sha or table["format"] != FORMAT:
            raise ValueError("table integrity")
        if set(package) != {"table", "sha256"} or set(table) != {"format", "volume", "revision", "routes"}:
            raise ValueError("table fields")
        revision = table["revision"]
        if type(revision) is not int or revision < 0 or not isinstance(table["volume"], str) or not isinstance(table["routes"], list):
            raise ValueError("table shape")
        last = None
        for row in table["routes"]:
            if set(row) != {"prefix", "outlet", "published"}:
                raise ValueError("row fields")
            edit = read_edit({"prefix": row["prefix"], "outlet": row["outlet"]})
            version = row["published"]
            if edit.outlet is None or edit.prefix.text != row["prefix"] or type(version) is not int or not 1 <= version <= revision or (last is not None and edit.prefix <= last):
                raise ValueError("table order or revision")
            last = edit.prefix
    except (KeyError, TypeError, ValueError, Fault, RecursionError) as exc:
        raise Fault(422, "bad-table", "交付表的摘要、顺序或版本不符合契约。") from exc
    return {"valid": True, "volume": table["volume"], "revision": revision,
            "routes": len(table["routes"]), "sha256": sha}
