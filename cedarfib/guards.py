"""Batch-scoped protection addresses (批内护址).

A release may carry a list of destination addresses that only this batch is
asked to protect.  The gate compares the real longest-prefix egress of every
protected address on the baseline view against a hypothetical view that applies
*all* of the batch edits at once.  The whole batch is signed off only when the
named egress is identical before and after for every protected address.

The decision reuses the compare semantics from :mod:`cedarfib.comparison`:

* ``same``     — identical hit (prefix and outlet);
* ``coverage`` — the matched prefix changed but the outlet name stayed the
  same (for example a withdrawn finer prefix inherited from an ancestor that
  names the same outlet); this is allowed;
* ``outlet``   — the outlet identity diverged, which covers an outlet rename,
  a lost egress (hit -> null) and a newly reachable route (null -> hit);
  every such address blocks the entire batch.

Because the proposed view is an in-memory overlay, a rejected gate never
touches the generation counter, the write-ahead log or the receipt table.
"""
from time import perf_counter

from .errors import Fault
from .forward import match
from .limits import GUARD_LIMIT
from .prefix import address
from .rules import Version
from .visibility import ReadView

# Canonical wire field is ``protected``.  The other spellings are accepted so
# that callers using the Chinese feature vocabulary (护址/守卫/办公地址) can
# integrate without a coordinated rename; the canonical digest only ever
# records the parsed address set.
GUARD_FIELDS = (
    "protected",
    "protected_addresses",
    "protection",
    "protection_addresses",
    "protect",
    "guards",
    "guard",
    "guard_addresses",
    "guarded",
    "guarded_addresses",
    "watch",
    "watch_addresses",
    "watched",
    "watched_addresses",
    "office",
    "office_addresses",
    "addresses",
    "anchors",
    "anchor_addresses",
    "sentinels",
    "keep_addresses",
    "stable_addresses",
    "check_addresses",
    "probe_addresses",
)

REASON_OUTLET_CHANGE = "outlet-change"
REASON_EGRESS_LOST = "egress-lost"
REASON_ROUTE_GAINED = "route-gained"


def _address_item(item):
    if isinstance(item, dict):
        for key in ("address", "ip", "addr", "host", "target"):
            if key in item:
                return item[key]
    return item


def read_guards(value):
    """Parse and canonicalize the optional protection address list.

    ``None`` or an empty list disables the gate for the release.  Non-empty
    lists hold 1..GUARD_LIMIT distinct IPv4/IPv6 addresses.  Addresses may be
    plain strings or ``{"address": ...}`` objects; a lone string is accepted
    as a one-address scope.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if isinstance(value, dict):
        for key in ("addresses", "protected", "guards", "items"):
            if key in value:
                value = value[key]
                break
        else:
            raise Fault(422, "guard-size", "保护地址须为地址数组。")
    if not isinstance(value, list):
        raise Fault(422, "guard-size", "保护地址须为地址数组，每批最多 64 个。")
    if not value:
        return ()
    if len(value) > GUARD_LIMIT:
        raise Fault(422, "guard-size", f"每批保护地址最多 {GUARD_LIMIT} 个。")
    parsed = []
    seen = set()
    for item in value:
        ip = address(_address_item(item))
        text = str(ip)
        if text in seen:
            raise Fault(422, "guard-repeat", "保护地址不可重复。")
        seen.add(text)
        parsed.append(ip)
    # Family first so dual-stack reports read IPv4 then IPv6 deterministically.
    parsed.sort(key=lambda ip: (ip.version, int(ip)))
    return tuple(parsed)


def looks_like_address_list(value):
    """Heuristic used to discover a guard list under an unrecognized field name."""
    if not isinstance(value, list) or not value:
        return False
    for item in value:
        if isinstance(item, str):
            continue
        if isinstance(item, dict) and any(
                isinstance(item.get(key), str)
                for key in ("address", "ip", "addr", "host", "target")):
            continue
        return False
    return True


def proposed_view(before, changes, next_revision):
    """Build the after-batch view without mutating the live volume."""
    active = dict(before.active)
    for edit in changes:
        # A withdrawn prefix is stored as Version(rev, None), exactly like a
        # real commit; longest-prefix matching then falls through to ancestors.
        active[edit.prefix] = Version(next_revision, edit.outlet)
    return ReadView(next_revision, active, before.layers)


def classify(before_hit, after_hit):
    """Return ``(change, reason, blocked)`` for one protected address."""
    before_outlet = (before_hit or {}).get("outlet")
    after_outlet = (after_hit or {}).get("outlet")
    if before_outlet == after_outlet:
        if (before_hit or {}).get("prefix") != (after_hit or {}).get("prefix"):
            return "coverage", None, False
        return "same", None, False
    if before_hit is None:
        return "outlet", REASON_ROUTE_GAINED, True
    if after_hit is None:
        return "outlet", REASON_EGRESS_LOST, True
    return "outlet", REASON_OUTLET_CHANGE, True


def evaluate(before_view, after_view, guards):
    records = []
    violations = []
    for ip in guards:
        before_hit = match(before_view, ip)
        after_hit = match(after_view, ip)
        change, reason, blocked = classify(before_hit, after_hit)
        # ``left/right`` mirrors POST compare; ``before/after`` and
        # ``original/proposed`` spell the same facts as 原命中/拟命中.
        record = {
            "address": str(ip),
            "left": before_hit,
            "right": after_hit,
            "before": before_hit,
            "after": after_hit,
            "original": before_hit,
            "proposed": after_hit,
            "change": change,
            "reason": reason,
            "blocked": blocked,
        }
        records.append(record)
        if blocked:
            violations.append(record)
    return records, violations


def rejection(release, revision, records, violations, elapsed_ms):
    scope = [str(ip) for ip in release.guards]
    return Fault(
        422, "guard",
        "保护地址在整批变更前后的出口不一致，已拒签整批；未建立新代次、日志帧或回执。",
        base=release.base,
        revision=revision,
        checked=len(records),
        blocked=len(violations),
        elapsed_ms=elapsed_ms,
        protected=scope,
        protected_addresses=scope,
        addresses=scope,
        probes=records,
        violations=violations,
        guard={
            "checked": len(records),
            "blocked": len(violations),
            "elapsed_ms": elapsed_ms,
            "probes": records,
            "violations": violations,
        },
    )


def check_batch(release, revision, active, layers):
    """Run the protection gate for one parsed release inside the volume mutex.

    Returns the success summary (with per-address records) or raises the
    rejection Fault.  The caller must hold the volume mutex so the baseline
    snapshot, the base-generation fence and the eventual commit are one
    serialized critical section.
    """
    started = perf_counter()
    before_view = ReadView(revision, active, layers)
    after_view = proposed_view(before_view, release.changes, revision + 1)
    records, violations = evaluate(before_view, after_view, release.guards)
    elapsed_ms = round((perf_counter() - started) * 1000, 3)
    if violations:
        raise rejection(release, revision, records, violations, elapsed_ms)
    return {
        "checked": len(records),
        "held": len(records),
        "blocked": 0,
        "elapsed_ms": elapsed_ms,
        "probes": records,
    }
