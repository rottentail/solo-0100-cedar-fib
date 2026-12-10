import hashlib
import json


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True, allow_nan=False).encode("utf-8")


def unique_members(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate object member")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def decode(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_members,
                      parse_constant=reject_constant)


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()
