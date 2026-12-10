"""Unit tests for batch-scoped protection addresses (stdlib unittest).

Run from the repository root:
    python3 -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from ipaddress import ip_address
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cedarfib.errors import Fault  # noqa: E402
from cedarfib.forward import match  # noqa: E402
from cedarfib.guards import classify, evaluate, proposed_view, read_guards  # noqa: E402
from cedarfib.prefix import Prefix  # noqa: E402
from cedarfib.release import parse_release  # noqa: E402
from cedarfib.rules import Version  # noqa: E402
from cedarfib.visibility import ReadView  # noqa: E402
from cedarfib.volume import Volume  # noqa: E402


def prefix(text):
    from cedarfib.prefix import parse_prefix
    return parse_prefix(text)


def view(routes, revision=1):
    """Build a live ReadView from {prefix-text: (outlet, revision)}."""
    active = {prefix(text): Version(rev, outlet) for text, (outlet, rev) in routes.items()}
    return ReadView(revision, active, ())


class GuardParsingTests(unittest.TestCase):
    def test_absent_and_empty_disable_gate(self):
        release = parse_release({"base": 0, "request": "r", "changes": [
            {"prefix": "0.0.0.0/0", "outlet": "harbor"}]})
        self.assertEqual(release.guards, ())
        self.assertNotIn("protected", release.wire())
        empty = parse_release({"base": 0, "request": "r", "changes": [
            {"prefix": "0.0.0.0/0", "outlet": "harbor"}], "protected": []})
        self.assertEqual(empty.guards, ())
        self.assertEqual(empty.digest, release.digest)

    def test_canonicalizes_order_and_family(self):
        release = parse_release({"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}],
            "protected": ["2001:DB8:0:1::1", "198.51.100.129"]})
        self.assertEqual([str(ip) for ip in release.guards],
                         ["198.51.100.129", "2001:db8:0:1::1"])
        self.assertEqual(release.wire()["protected"],
                         ["198.51.100.129", "2001:db8:0:1::1"])

    def test_alias_field_accepted_and_shares_identity(self):
        canonical = parse_release({"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}],
            "protected": ["198.51.100.129"]})
        for alias in ("protected_addresses", "guards", "guard_addresses",
                      "watch_addresses", "office_addresses", "addresses"):
            aliased = parse_release({"base": 1, "request": "r", "changes": [
                {"prefix": "10.0.0.0/8", "outlet": "e"}],
                alias: ["198.51.100.129"]})
            self.assertEqual(aliased.guards, canonical.guards, alias)
            self.assertEqual(aliased.digest, canonical.digest, alias)

    def test_unknown_address_list_field_discovered(self):
        release = parse_release({"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}],
            "mystery_guards": ["198.51.100.129"]})
        self.assertEqual([str(ip) for ip in release.guards], ["198.51.100.129"])

    def test_scope_changes_digest(self):
        base = {"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}]}
        one = parse_release({**base, "protected": ["198.51.100.129"]}).digest
        two = parse_release({**base, "protected": ["198.51.100.130"]}).digest
        fewer = parse_release({**base, "protected": ["198.51.100.129", "198.51.100.130"]}).digest
        self.assertNotEqual(one, two)
        self.assertNotEqual(one, fewer)

    def test_duplicate_and_limit_and_bad_address(self):
        with self.assertRaises(Fault) as ctx:
            read_guards(["198.51.100.1", "198.51.100.1"])
        self.assertEqual(ctx.exception.status, 422)
        with self.assertRaises(Fault):
            read_guards([f"10.0.0.{i}" for i in range(65)])
        with self.assertRaises(Fault):
            read_guards(["not-an-address"])
        with self.assertRaises(Fault):
            read_guards(["198.51.100.1%eth0"])

    def test_multiple_alias_fields_rejected(self):
        with self.assertRaises(Fault):
            parse_release({"base": 1, "request": "r", "changes": [
                {"prefix": "10.0.0.0/8", "outlet": "e"}],
                "protected": ["198.51.100.1"], "guards": ["198.51.100.2"]})

    def test_object_items_and_lone_string(self):
        objects = parse_release({"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}],
            "protected": [{"address": "198.51.100.9"}, {"ip": "2001:db8::9"}]})
        self.assertEqual([str(ip) for ip in objects.guards],
                         ["198.51.100.9", "2001:db8::9"])
        lone = parse_release({"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}],
            "protected": "198.51.100.9"})
        self.assertEqual([str(ip) for ip in lone.guards], ["198.51.100.9"])
        nested = parse_release({"base": 1, "request": "r", "changes": [
            {"prefix": "10.0.0.0/8", "outlet": "e"}],
            "guard": {"addresses": ["198.51.100.9"]}})
        self.assertEqual([str(ip) for ip in nested.guards], ["198.51.100.9"])


class ClassificationTests(unittest.TestCase):
    def test_same_and_coverage_are_held(self):
        same = {"prefix": "10.0.0.0/8", "outlet": "office", "published": 1}
        self.assertEqual(classify(same, same), ("same", None, False))
        fine = {"prefix": "10.1.0.0/16", "outlet": "office", "published": 1}
        ancestor = {"prefix": "10.0.0.0/8", "outlet": "office", "published": 1}
        self.assertEqual(classify(fine, ancestor), ("coverage", None, False))

    def test_three_blocking_transitions(self):
        hit = {"prefix": "10.0.0.0/8", "outlet": "office", "published": 1}
        other = {"prefix": "10.0.0.0/8", "outlet": "relay", "published": 2}
        self.assertEqual(classify(hit, other), ("outlet", "outlet-change", True))
        self.assertEqual(classify(hit, None), ("outlet", "egress-lost", True))
        self.assertEqual(classify(None, hit), ("outlet", "route-gained", True))
        self.assertEqual(classify(None, None), ("same", None, False))

    def test_dual_stack_does_not_cross_families(self):
        before = view({
            "198.51.100.0/24": ("office", 1),
            "2001:db8::/32": ("quartz", 1),
        })
        records, violations = evaluate(
            before, before,
            [ip_address("198.51.100.5"),
             ip_address("2001:db8::5")])
        self.assertEqual(len(records), 2)
        self.assertEqual(violations, [])
        self.assertEqual(records[0]["before"]["outlet"], "office")
        self.assertEqual(records[1]["before"]["outlet"], "quartz")

    def test_stacked_edits_only_block_in_combination(self):
        # Baseline: fine /25 and ancestor /24 share the outlet name office.
        baseline = view({
            "198.51.100.0/24": ("office", 1),
            "198.51.100.128/25": ("office", 1),
        })
        guard = ip_address("198.51.100.129")

        def edits(*specs):
            from cedarfib.rules import Edit
            return tuple(Edit(prefix(text), outlet) for text, outlet in specs)

        withdraw_fine = edits(("198.51.100.128/25", None))
        retarget_ancestor = edits(("198.51.100.0/24", "relay"))
        stacked = withdraw_fine + retarget_ancestor

        after_edit1 = proposed_view(baseline, withdraw_fine, 2)
        r1, v1 = evaluate(baseline, after_edit1, [guard])
        self.assertFalse(r1[0]["blocked"])
        self.assertEqual(r1[0]["change"], "coverage")
        self.assertEqual(match(after_edit1, guard)["outlet"], "office")

        after_edit2 = proposed_view(baseline, retarget_ancestor, 2)
        r2, v2 = evaluate(baseline, after_edit2, [guard])
        self.assertFalse(r2[0]["blocked"])
        self.assertEqual(r2[0]["change"], "same")
        self.assertEqual(match(after_edit2, guard)["outlet"], "office")

        after_stack = proposed_view(baseline, stacked, 3)
        r3, v3 = evaluate(baseline, after_stack, [guard])
        self.assertTrue(r3[0]["blocked"])
        self.assertEqual(r3[0]["reason"], "outlet-change")
        self.assertEqual(r3[0]["before"]["outlet"], "office")
        self.assertEqual(r3[0]["after"]["outlet"], "relay")
        self.assertEqual(len(v3), 1)


class VolumeTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cedar-guard-unit-")
        self.path = Path(self.tmp.name)
        self.volume = Volume(str(self.path))

    def tearDown(self):
        self.volume.close()
        self.tmp.cleanup()

    def release(self, request, base, changes, guards=None):
        body = {"request": request, "base": base, "changes": changes}
        if guards is not None:
            body["protected"] = guards
        return parse_release(body)

    def seed(self):
        return self.volume.commit(self.release("seed", 0, [
            {"prefix": "198.51.100.0/24", "outlet": "office"},
            {"prefix": "198.51.100.128/25", "outlet": "office"},
            {"prefix": "2001:db8:0:1::/64", "outlet": "office"},
            {"prefix": "2001:db8:0:1::1/128", "outlet": "office"},
        ]))

    def test_rejection_leaves_no_generation_frame_or_receipt(self):
        self.seed()
        wal = self.path / "cedar.wal"
        size_after_seed = wal.stat().st_size
        rejected = self.release("bad-stack", 1, [
            {"prefix": "198.51.100.128/25", "outlet": None},
            {"prefix": "198.51.100.0/24", "outlet": "relay"},
            {"prefix": "2001:db8:0:1::1/128", "outlet": None},
            {"prefix": "2001:db8:0:1::/64", "outlet": "relay"},
        ], guards=["198.51.100.129", "2001:db8:0:1::1"])
        with self.assertRaises(Fault) as ctx:
            self.volume.commit(rejected)
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.body["code"], "guard")
        self.assertEqual(self.volume.revision, 1)
        self.assertEqual(wal.stat().st_size, size_after_seed)
        self.assertNotIn("bad-stack", self.volume.receipts)
        with self.assertRaises(Fault) as missing:
            self.volume.receipt("bad-stack")
        self.assertEqual(missing.exception.status, 404)
        # Live state untouched: fine prefix still serves office.
        view = self.volume.view()
        self.assertEqual(match(view, ip_address("198.51.100.129"))["prefix"],
                         "198.51.100.128/25")

    def test_approved_guard_release_and_restart_receipt(self):
        self.seed()
        approved = self.release("good-inherit", 1, [
            {"prefix": "198.51.100.128/25", "outlet": None},
            {"prefix": "2001:db8:0:1::1/128", "outlet": None},
        ], guards=["198.51.100.129", "2001:db8:0:1::1"])
        wire, repeated, guard = self.volume.commit(approved)
        self.assertFalse(repeated)
        self.assertEqual(wire["revision"], 2)
        self.assertEqual(guard["blocked"], 0)
        self.assertEqual(len(guard["probes"]), 2)
        digest = wire["digest"]
        self.volume.close()
        restarted = Volume(str(self.path))
        try:
            receipt = restarted.receipt("good-inherit")
            self.assertEqual(receipt["digest"], digest)
            self.assertEqual(receipt["revision"], 2)
            view = restarted.view()
            hit = match(view, ip_address("198.51.100.129"))
            self.assertEqual((hit["prefix"], hit["outlet"]), ("198.51.100.0/24", "office"))
            hit6 = match(view, ip_address("2001:db8:0:1::1"))
            self.assertEqual((hit6["prefix"], hit6["outlet"]), ("2001:db8:0:1::/64", "office"))
        finally:
            restarted.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
