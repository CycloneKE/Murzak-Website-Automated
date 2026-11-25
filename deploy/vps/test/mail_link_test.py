"""Tests for deploy/vps/bin/murzak-mail-link.

No network and no server. Run with
    python deploy/vps/test/mail_link_test.py -v
"""
import importlib.machinery
import importlib.util
import json
import pathlib
import sys
import unittest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"

loader = importlib.machinery.SourceFileLoader("mail_link", str(BIN / "murzak-mail-link"))
spec = importlib.util.spec_from_loader("mail_link", loader)
ml = importlib.util.module_from_spec(spec)
sys.modules["mail_link"] = ml  # before exec: dataclasses look their module up here
loader.exec_module(ml)

ACTIVE = {"account_status": "Active", "selected_services": []}
SHARED = "no-reply@murzaktech.tech"


def order(**kw):
    fields = dict(
        name="CO-1", status="Paid", created="2026-01-01 00:00:00", state="live",
        plan_id="mail-starter", domain="acme.co.ke", business_name="Acme",
        owner_local_part="jane", stalwart_domain_id="d-1",
    )
    fields.update(kw)
    return ml.MailOrder(**fields)


def setup(**kw):
    value = {
        "state": "live", "planId": "mail-starter", "domain": "acme.co.ke", "businessName": "Acme",
        "stalwartDomainId": "d-1",
        "mailboxes": [{"localPart": "jane", "passwordSet": True}, {"localPart": "sales"}],
    }
    value.update(kw)
    return value


def row(config, **kw):
    value = {"name": "CO-1", "status": "Paid", "creation": "2026-01-01 00:00:00.000000",
             "config_json": config if isinstance(config, (str, type(None))) else json.dumps(config)}
    value.update(kw)
    return value


class ParseOrdersTest(unittest.TestCase):
    def test_reads_the_stored_mail_setup(self):
        got = ml.parse_orders([row({"shopProgress": {}, "mailSetup": setup()})])
        self.assertEqual(got, [order(created="2026-01-01 00:00:00.000000")])

    def test_stalwart_domain_id_is_optional(self):
        stored = setup()
        del stored["stalwartDomainId"]
        self.assertIsNone(ml.parse_orders([row({"mailSetup": stored})])[0].stalwart_domain_id)

    def test_missing_optional_fields_are_empty_and_never_good(self):
        stored = {"domain": "acme.co.ke", "mailboxes": [{"localPart": "jane"}]}
        got = ml.parse_orders([row({"mailSetup": stored})])
        self.assertEqual((got[0].state, got[0].plan_id, got[0].business_name), ("", "", ""))
        self.assertEqual(ml.good_orders(ACTIVE, got), [])

    def test_unusable_rows_are_skipped_without_raising(self):
        configs = [
            None, "", "{not json", "[]", "7", "null", '"mailSetup"', "[" * 100000,
            {}, {"mailSetup": None}, {"mailSetup": "live"}, {"mailSetup": []},
            {"mailSetup": setup(domain="")},
            {"mailSetup": setup(domain=None)},
            {"mailSetup": setup(domain=5)},
            {"mailSetup": setup(mailboxes=None)},
            {"mailSetup": setup(mailboxes=[])},
            {"mailSetup": setup(mailboxes={"0": {"localPart": "jane"}})},
            {"mailSetup": setup(mailboxes=["jane"])},
            {"mailSetup": setup(mailboxes=[{}])},
            {"mailSetup": setup(mailboxes=[{"localPart": ""}])},
            {"mailSetup": setup(mailboxes=[{"localPart": 3}])},
            # only the first mailbox is the owner's
            {"mailSetup": setup(mailboxes=[{"localPart": ""}, {"localPart": "sales"}])},
        ]
        for config in configs:
            with self.subTest(config=str(config)[:80]):
                self.assertEqual(ml.parse_orders([row(config)]), [])
        self.assertEqual(ml.parse_orders([{"name": "CO-2"}]), [])

    def test_a_bad_row_does_not_hide_a_good_one(self):
        rows = [row("{not json", name="BAD"), row({"mailSetup": setup()}, name="GOOD")]
        self.assertEqual([o.name for o in ml.parse_orders(rows)], ["GOOD"])


class GoodOrdersTest(unittest.TestCase):
    def test_good_orders_filters_every_lapse_signal(self):
        a = {"account_status": "Active", "selected_services": []}
        self.assertEqual(len(ml.good_orders(a, [order()])), 1)
        self.assertEqual(ml.good_orders(a, [order(state="provisioned")]), [])
        self.assertEqual(ml.good_orders(a, [order(status="Cancelled")]), [])
        self.assertEqual(ml.good_orders({**a, "account_status": "Suspended"}, [order()]), [])
        row = {"service_id": "mail-starter", "status": "Suspended"}
        self.assertEqual(ml.good_orders({**a, "selected_services": [row]}, [order()]), [])

    def test_deleted_order_and_cancelled_account_are_lapsed(self):
        self.assertEqual(ml.good_orders(ACTIVE, [order(status="Deleted")]), [])
        for status in ("Cancelled", "cancelled", "SUSPENDED"):
            with self.subTest(status=status):
                self.assertEqual(ml.good_orders({**ACTIVE, "account_status": status}, [order()]), [])

    def test_only_this_plans_suspended_row_counts(self):
        rows = [{"service_id": "pos-duka", "status": "Suspended"},
                {"service_id": "mail-starter", "status": "Active"}]
        self.assertEqual(len(ml.good_orders({**ACTIVE, "selected_services": rows}, [order()])), 1)

    def test_blank_account_fields_count_as_active(self):
        for account in ({}, {"account_status": None, "selected_services": None}):
            with self.subTest(account=account):
                self.assertEqual(len(ml.good_orders(account, [order()])), 1)

    def test_good_orders_oldest_first(self):
        got = ml.good_orders(ACTIVE, [order(name="B", created="2026-02-01"), order(name="A", created="2026-01-01")])
        self.assertEqual([o.name for o in got], ["A", "B"])


class SenderNameTest(unittest.TestCase):
    def test_sender_name_is_cleaned(self):
        self.assertEqual(ml.sender_name('Acme <b> "Traders"\r\nBcc: x@y', "acme.co.ke"), "Acme b Traders Bcc: x@y")
        self.assertEqual(ml.sender_name(' <> ', "acme.co.ke"), "acme.co.ke")
        self.assertEqual(len(ml.sender_name("x" * 300, "a.ke")), 100)

    def test_backslashes_and_control_characters(self):
        self.assertEqual(ml.sender_name("A\\cme\x00Tra\x7fders\x85Ltd\t ", "a.ke"), "Acme Tra ders Ltd")
        self.assertEqual(ml.sender_name("\r\n\t", "a.ke"), "a.ke")

    def test_cut_never_leaves_a_trailing_space(self):
        # Frappe strips document names, so a trailing space would never match the saved account.
        self.assertEqual(ml.sender_name("x" * 99 + " Ltd", "a.ke"), "x" * 99)


class PlanSiteTest(unittest.TestCase):
    def test_plan_site(self):
        shared = "no-reply@murzaktech.tech"
        mine = {"name": "Acme", "emailId": "accounts@acme.co.ke"}
        rec = {"accountName": "Acme", "emailId": "accounts@acme.co.ke"}
        own = {"name": "My Gmail", "emailId": "me@gmail.com"}
        p = ml.plan_site
        self.assertEqual(p(None, None, order(), shared, False), "apply_domain")
        self.assertEqual(p(mine, rec, order(), shared, True), "noop")
        self.assertEqual(p(mine, rec, order(), shared, False), "apply_domain")
        self.assertEqual(p(mine, rec, None, shared, True), "apply_shared")
        self.assertEqual(p(mine, rec, None, None, True), "leave")
        self.assertEqual(p(own, rec, order(), shared, True), "skip_customer")
        self.assertEqual(p(mine, None, None, shared, True), "skip_customer")
        self.assertEqual(p({"name": "Murzak POS", "emailId": shared}, None, None, shared, False), "noop")
        self.assertEqual(p({"name": "Murzak POS", "emailId": shared}, None, order(), shared, False), "apply_domain")

    def test_empty_site(self):
        self.assertEqual(ml.plan_site(None, None, None, SHARED, False), "apply_shared")
        self.assertEqual(ml.plan_site(None, None, None, None, False), "leave")

    def test_record_missing_keys_never_proves_ownership(self):
        mine = {"name": "Acme", "emailId": "accounts@acme.co.ke"}
        for rec in ({}, {"retryAfter": 5.0}, {"accountName": "Acme"}, {"emailId": "accounts@acme.co.ke"}):
            with self.subTest(record=rec):
                self.assertEqual(ml.plan_site(mine, rec, order(), SHARED, True), "skip_customer")

    def test_record_must_match_name_and_address(self):
        rec = {"accountName": "Acme", "emailId": "accounts@acme.co.ke"}
        for current in ({"name": "Renamed", "emailId": "accounts@acme.co.ke"},
                        {"name": "Acme", "emailId": "me@gmail.com"}):
            with self.subTest(current=current):
                self.assertEqual(ml.plan_site(current, rec, None, SHARED, True), "skip_customer")

    def test_unset_shared_sender_matches_nothing(self):
        for shared in (None, ""):
            for address in (None, ""):
                with self.subTest(shared=shared, address=address):
                    current = {"name": "Theirs", "emailId": address}
                    self.assertEqual(ml.plan_site(current, None, order(), shared, True), "skip_customer")

    def test_changed_domain_is_applied(self):
        mine = {"name": "Acme", "emailId": "accounts@acme.co.ke"}
        rec = {"accountName": "Acme", "emailId": "accounts@acme.co.ke"}
        self.assertEqual(ml.plan_site(mine, rec, order(domain="acme.com"), SHARED, True), "apply_domain")

    def test_shared_sender_is_never_a_noop_when_an_order_is_live(self):
        current = {"name": "Murzak POS", "emailId": SHARED}
        rec = {"accountName": "Murzak POS", "emailId": SHARED}
        self.assertEqual(ml.plan_site(current, rec, order(), SHARED, True), "apply_domain")


if __name__ == "__main__":
    unittest.main()
