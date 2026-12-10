from .prefix import ancestors


def entry(prefix, version):
    return {"prefix": prefix.text, "outlet": version.outlet, "published": version.revision}


def chain(view, ip):
    """All visible covering matches of ``ip`` from the most specific prefix down.

    Withdrawn prefixes (``outlet is None``) are absent from the result, matching
    the semantics of :func:`match`.
    """
    rows = []
    for prefix in ancestors(ip):
        version = view.version(prefix)
        if version is not None and version.outlet is not None:
            rows.append(entry(prefix, version))
    return rows


def match(view, ip):
    for row in chain(view, ip):
        return row
    return None


def drill(view, ip, disabled):
    """Interpret one address under a request-scoped set of unavailable outlets.

    The drill is read-only: it never changes the view or the forwarding table.
    Rows whose outlet is in ``disabled`` are skipped, and the first still-usable
    match becomes the rehearsal choice.
    """
    rows = chain(view, ip)
    normal = rows[0] if rows else None
    skipped, selected = [], None
    for row in rows:
        if row["outlet"] in disabled:
            skipped.append(row)
        elif selected is None:
            selected = row
    if selected is not None:
        outcome = "normal" if selected == normal else "fallback"
    elif normal is None:
        outcome = "uncovered"
    else:
        outcome = "exhausted"
    return {"address": str(ip), "revision": view.revision, "normal": normal,
            "match": selected, "skipped": skipped, "outcome": outcome}


def probe(view, ip):
    return {"address": str(ip), "revision": view.revision, "match": match(view, ip)}
