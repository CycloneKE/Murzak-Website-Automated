"""Tests for deploy/vps/bin/murzak-mail-link.

No network and no server. Run with
    python deploy/vps/test/mail_link_test.py -v
"""
import base64
import email.message
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
import urllib.parse
import urllib.request
import urllib.response
from unittest import mock

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "stalwart"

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

    def test_addresses_compare_without_case_and_names_with_it(self):
        """Finding M6."""
        rec = {"accountName": "Acme", "emailId": "accounts@acme.co.ke"}
        upper = {"name": "Acme", "emailId": "Accounts@ACME.co.ke"}
        self.assertEqual(ml.plan_site(upper, rec, order(), SHARED, True), "noop")
        self.assertEqual(ml.plan_site(upper, rec, None, SHARED, True), "apply_shared")
        shared_upper = {"name": "Murzak POS", "emailId": SHARED.upper()}
        self.assertEqual(ml.plan_site(shared_upper, None, None, SHARED, False), "noop")
        self.assertEqual(ml.plan_site(shared_upper, None, order(), SHARED, False), "apply_domain")
        renamed = {"name": "ACME", "emailId": "accounts@acme.co.ke"}
        self.assertEqual(ml.plan_site(renamed, rec, None, SHARED, True), "skip_customer")
        self.assertTrue(ml._is_sender(upper, "Acme", "accounts@acme.co.ke"))
        self.assertFalse(ml._is_sender(renamed, "Acme", "accounts@acme.co.ke"))


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def reply(method, result):
    return {"methodResponses": [[method, result, "c0"]]}


class FakeHttp:
    """Answers with recorded replies (fixture names) or given bodies, in order."""

    def __init__(self, *replies):
        self.replies = [fixture(f"{r}-response") if isinstance(r, str) else r for r in replies]
        self.bodies = []
        self.sent_to = []

    def __call__(self, url, headers, body):
        self.sent_to.append((url, headers))
        self.bodies.append(json.loads(json.dumps(body)))  # exactly what would go on the wire
        return 200, self.replies.pop(0)


def stalwart(*replies):
    fake = FakeHttp(*replies)
    return ml.Stalwart("http://x/", "Bearer KEY123", http=fake), fake


def account_reply(aliases=None, **fields):
    """The recorded account reply with other aliases (None: as before `accounts` was added)."""
    body = fixture("account-get-response")
    item = body["methodResponses"][0][1]["list"][0]
    if aliases is None:
        del item["aliases"]["1"]
    else:
        item["aliases"] = aliases
    item.update(fields)
    return body


def alias(name, domain_id="d", **fields):
    return {"name": name, "domainId": domain_id, "enabled": True, "description": None, **fields}


class StalwartRequestsTest(unittest.TestCase):
    def assert_sent(self, fake, *names):
        self.assertEqual(fake.bodies, [fixture(f"{name}-request") for name in names])
        for sent in fake.sent_to:
            self.assertEqual(sent, ("http://x/jmap", {"Authorization": "Bearer KEY123"}))

    def test_domain(self):
        s, fake = stalwart("domain-get")
        self.assertEqual(s.domain("mailprobe.example.com"),
                         {"id": "d", "description": "murzak-mail-probe throwaway domain (safe to delete)"})
        self.assert_sent(fake, "domain-get")

    def test_account(self):
        s, fake = stalwart("account-get")
        recorded = fixture("account-get-response")["methodResponses"][0][1]["list"][0]
        self.assertEqual(s.account("d", "owner"), {"id": "h", "aliases": recorded["aliases"]})
        self.assert_sent(fake, "account-get")

    def test_ensure_alias(self):
        s, fake = stalwart(account_reply(), "alias-add")
        self.assertIsNone(s.ensure_alias("h", "d", "accounts"))
        self.assert_sent(fake, "account-get", "alias-add")

    def test_list_credentials(self):
        s, fake = stalwart("credential-list")
        # The recorded reply also has a secret and a notFound id; neither comes back.
        self.assertEqual(s.list_credentials("h"), [{"id": "b", "description": "murzak-erp:probe"}])
        self.assert_sent(fake, "credential-list")

    def test_create_credential(self):
        s, fake = stalwart("credential-create")
        self.assertEqual(s.create_credential("h", "murzak-erp:probe"), ("b", "<redacted>"))
        self.assert_sent(fake, "credential-create")

    def test_delete_credential(self):
        s, fake = stalwart("credential-delete")
        self.assertIsNone(s.delete_credential("h", "c"))
        self.assert_sent(fake, "credential-delete")


class StalwartReadTest(unittest.TestCase):
    def test_domain_is_matched_by_name_only(self):
        s, _ = stalwart("domain-get", "domain-get")
        self.assertEqual(s.domain("MailProbe.Example.COM")["id"], "d")
        self.assertIsNone(s.domain("example.com"))

    def test_domain_without_description(self):
        s, _ = stalwart(reply("x:Domain/get", {"list": [{"id": "z", "name": "a.ke", "description": None}]}))
        self.assertEqual(s.domain("a.ke"), {"id": "z", "description": ""})

    def test_account_matches_real_mailbox_names_in_that_domain_only(self):
        s, _ = stalwart("account-get", "account-get", "account-get")
        self.assertIsNone(s.account("d", "accounts"))  # an extra address, not a mailbox
        self.assertIsNone(s.account("other", "owner"))
        self.assertEqual(s.account("d", "Owner")["id"], "h")

    def test_account_without_aliases(self):
        body = account_reply(aliases={})
        del body["methodResponses"][0][1]["list"][0]["aliases"]
        s, _ = stalwart(body)
        self.assertEqual(s.account("d", "owner"), {"id": "h", "aliases": {}})


class EnsureAliasTest(unittest.TestCase):
    def added(self, aliases):
        s, fake = stalwart(account_reply(aliases), reply("x:Account/set", {"updated": {"h": None}}))
        s.ensure_alias("h", "d", "accounts")
        return fake.bodies[1]["methodCalls"][0][1]["update"]["h"]

    def test_ensure_alias_is_noop_when_present(self):
        s, fake = stalwart("account-get")
        s.ensure_alias("h", "d", "accounts")
        self.assertEqual(fake.bodies, [fixture("account-get-request")])

    def test_only_a_free_index_is_written(self):
        entry = {"name": "accounts", "domainId": "d", "enabled": True}
        self.assertEqual(self.added({}), {"aliases/0": entry})
        self.assertEqual(self.added({"1": alias("keep")}), {"aliases/0": entry})
        self.assertEqual(self.added({"0": alias("a"), "2": alias("b")}), {"aliases/1": entry})

    def test_same_name_on_another_domain_does_not_count(self):
        self.assertEqual(list(self.added({"0": alias("accounts", "other")})), ["aliases/1"])

    def refused(self, body, account_id="h"):
        s, fake = stalwart(body)
        with self.assertRaises(ml.StalwartError):
            s.ensure_alias(account_id, "d", "accounts")
        self.assertEqual(len(fake.bodies), 1)  # nothing was written

    def test_a_disabled_alias_is_neither_accepted_nor_rewritten(self):
        self.refused(account_reply({"0": alias("accounts", enabled=False)}))

    def test_unknown_account(self):
        self.refused(account_reply(), account_id="nobody")

    def test_aliases_of_an_unknown_shape_are_never_written_over(self):
        for aliases in ([alias("keep")], "keep", {"0": "keep"}):
            with self.subTest(aliases=aliases):
                self.refused(account_reply(aliases))


CALLS = (
    ("x:Domain/get", lambda s: s.domain("acme.co.ke")),
    ("x:Account/get", lambda s: s.account("d", "jane")),
    ("x:Account/get", lambda s: s.ensure_alias("h", "d", "accounts")),
    ("x:AppPassword/get", lambda s: s.list_credentials("h")),
    ("x:AppPassword/set", lambda s: s.create_credential("h", "murzak-erp:site")),
    ("x:AppPassword/set", lambda s: s.delete_credential("h", "c")),
)


class StalwartErrorsTest(unittest.TestCase):
    def fails(self, call, *replies):
        s, fake = stalwart(*replies)
        with self.assertRaises(ml.StalwartError) as caught:
            call(s)
        return str(caught.exception), fake

    def test_errors_carry_no_request_data(self):
        s = ml.Stalwart("http://x", "Bearer KEY123", http=lambda *a: (500, {}))
        with self.assertRaises(ml.StalwartError) as c:
            s.domain("acme.co.ke")
        self.assertNotIn("KEY123", str(c.exception))
        self.assertNotIn("acme.co.ke", str(c.exception))
        self.assertEqual(str(c.exception), "x:Domain/get: http 500")

    def test_transport_exceptions_are_wrapped_without_their_message(self):
        def broken(url, headers, body):
            raise ValueError(f"Invalid header value {headers['Authorization']}")

        s = ml.Stalwart("http://x", "Bearer KEY123", http=broken)
        with self.assertRaises(ml.StalwartError) as c:
            s.domain("acme.co.ke")
        self.assertEqual(str(c.exception), "x:Domain/get: transport ValueError")
        self.assertNotIn("KEY123", "".join(traceback.format_exception(c.exception)))

    def test_method_error_with_http_200(self):
        body = {"methodResponses": [["error", {"type": "forbidden", "description": "KEY123"}, "c0"]]}
        for method, call in CALLS:
            with self.subTest(method=method):
                message, fake = self.fails(call, body)
                self.assertEqual(message, f"{method}: forbidden")
                self.assertEqual(len(fake.bodies), 1)

    def test_an_error_type_that_is_not_a_plain_word_is_dropped(self):
        for kind in ("bad KEY123", "x\ny", "a" * 200, 7, None):
            with self.subTest(kind=kind):
                body = {"methodResponses": [["error", {"type": kind}, "c0"]]}
                message, _ = self.fails(CALLS[0][1], body)
                self.assertEqual(message, "x:Domain/get: unknown")

    def test_malformed_replies(self):
        bodies = (None, 7, [], {}, {"methodResponses": []}, {"methodResponses": [[]]},
                  {"methodResponses": "no"}, reply("x:Other/get", {"list": []}),
                  reply("x:Domain/get", None), reply("x:Domain/get", {}),
                  reply("x:Domain/get", {"list": ["d"]}))
        for body in bodies:
            with self.subTest(body=body):
                message, _ = self.fails(CALLS[0][1], body)
                self.assertEqual(message, "x:Domain/get: malformed response")

    def test_a_listed_object_without_an_id_is_malformed(self):
        body = reply("x:AppPassword/get", {"list": [{"description": "murzak-erp:site"}]})
        message, _ = self.fails(lambda s: s.list_credentials("h"), body)
        self.assertEqual(message, "x:AppPassword/get: malformed response")

    def test_not_updated(self):
        refusal = {"notUpdated": {"h": {"type": "invalidPatch", "description": "accounts"}}}
        message, _ = self.fails(lambda s: s.ensure_alias("h", "d", "accounts"),
                                account_reply(), reply("x:Account/set", refusal))
        self.assertEqual(message, "x:Account/set: invalidPatch")

    def test_not_created(self):
        refusal = {"notCreated": {"k1": {"type": "overQuota", "description": "murzak-erp:site"}}}
        message, _ = self.fails(lambda s: s.create_credential("h", "murzak-erp:site"),
                                reply("x:AppPassword/set", refusal))
        self.assertEqual(message, "x:AppPassword/set: overQuota")

    def test_not_destroyed(self):
        refusal = {"notDestroyed": {"c": {"type": "forbidden"}}}
        message, _ = self.fails(lambda s: s.delete_credential("h", "c"),
                                reply("x:AppPassword/set", refusal))
        self.assertEqual(message, "x:AppPassword/set: forbidden")

    def test_deleting_what_is_already_gone_is_success(self):
        s, _ = stalwart(reply("x:AppPassword/set", {"notDestroyed": {"c": {"type": "notFound"}}}))
        self.assertIsNone(s.delete_credential("h", "c"))

    def test_an_unconfirmed_change_is_an_error(self):
        cases = (
            ("x:Account/set", {}, lambda s: s.ensure_alias("h", "d", "accounts"), [account_reply()]),
            ("x:Account/set", {"updated": {"other": None}},
             lambda s: s.ensure_alias("h", "d", "accounts"), [account_reply()]),
            ("x:AppPassword/set", {}, lambda s: s.create_credential("h", "n"), []),
            ("x:AppPassword/set", {"created": {"k1": None}}, lambda s: s.create_credential("h", "n"), []),
            ("x:AppPassword/set", {}, lambda s: s.delete_credential("h", "c"), []),
            ("x:AppPassword/set", {"destroyed": ["other"]}, lambda s: s.delete_credential("h", "c"), []),
        )
        for method, result, call, before in cases:
            with self.subTest(method=method, result=result):
                self.fails(call, *before, reply(method, result))

    def test_a_credential_without_a_secret_is_deleted_again(self):
        message, fake = self.fails(lambda s: s.create_credential("h", "n"),
                                   reply("x:AppPassword/set", {"created": {"k1": {"id": "c"}}}),
                                   "credential-delete")
        self.assertEqual(message, "x:AppPassword/set: malformed response")
        self.assertEqual(fake.bodies[1], fixture("credential-delete-request"))

    def test_a_failed_removal_does_not_hide_the_create_error(self):
        message, _ = self.fails(lambda s: s.create_credential("h", "n"),
                                reply("x:AppPassword/set", {"created": {"k1": {"id": "c"}}}),
                                {"methodResponses": [["error", {"type": "forbidden"}, "c0"]]})
        self.assertEqual(message, "x:AppPassword/set: malformed response")

    def test_a_created_secret_without_an_id_is_not_in_the_error(self):
        message, fake = self.fails(
            lambda s: s.create_credential("h", "n"),
            reply("x:AppPassword/set", {"created": {"k1": {"secret": "hunter2-secret"}}}))
        self.assertEqual(message, "x:AppPassword/set: malformed response")
        self.assertEqual(len(fake.bodies), 1)

    def test_blank_ids_are_refused_before_any_request(self):
        # Without accountId the server would act on the admin's own account.
        for blank in ("", None):
            for call in (lambda s: s.list_credentials(blank), lambda s: s.create_credential(blank, "n"),
                         lambda s: s.delete_credential(blank, "c"),
                         lambda s: s.delete_credential("h", blank),
                         lambda s: s.ensure_alias(blank, "d", "accounts")):
                with self.subTest(blank=blank):
                    _, fake = self.fails(call)
                    self.assertEqual(fake.bodies, [])


class DefaultHttpTest(unittest.TestCase):
    """The built-in transport, with urllib's own connection step replaced: no network."""

    def answer(self, code, body=b"", headers=()):
        seen = []

        def http_open(handler, request):
            seen.append(request)
            fields = email.message.Message()
            for key, value in headers:
                fields[key] = value
            response = urllib.response.addinfourl(io.BytesIO(body), fields, request.full_url, code)
            response.msg = "reason"
            return response

        return seen, mock.patch.object(urllib.request.HTTPHandler, "http_open", http_open)

    def test_posts_json_with_the_auth_header_and_a_timeout(self):
        seen, patched = self.answer(200, json.dumps(fixture("domain-get-response")).encode())
        with patched:
            got = ml.Stalwart("http://x", "Bearer KEY123").domain("mailprobe.example.com")
        self.assertEqual(got["id"], "d")
        (request,) = seen
        self.assertEqual((request.get_method(), request.full_url, request.timeout),
                         ("POST", "http://x/jmap", 15))
        self.assertEqual(request.get_header("Authorization"), "Bearer KEY123")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), fixture("domain-get-request"))

    def test_redirects_are_not_followed(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                seen, patched = self.answer(code, headers=[("Location", "http://elsewhere/jmap")])
                with patched, self.assertRaises(ml.StalwartError) as c:
                    ml.Stalwart("http://x", "Bearer KEY123").domain("a.ke")
                self.assertEqual(str(c.exception), f"x:Domain/get: http {code}")
                self.assertEqual(len(seen), 1)

    def test_http_failure_and_non_json_reply(self):
        for code, body, expected in ((401, b"KEY123", "http 401"), (200, b"<html>", "malformed response")):
            with self.subTest(code=code):
                _, patched = self.answer(code, body)
                with patched, self.assertRaises(ml.StalwartError) as c:
                    ml.Stalwart("http://x", "Bearer KEY123").domain("a.ke")
                self.assertEqual(str(c.exception), f"x:Domain/get: {expected}")

    def test_a_bad_header_value_is_not_echoed(self):
        # http.client puts the whole header into this ValueError, before connecting.
        refuse = mock.patch.object(http.client.HTTPConnection, "connect",
                                   side_effect=AssertionError("tried to connect"))
        with refuse, self.assertRaises(ml.StalwartError) as c:
            ml.Stalwart("http://x", "Bearer KEY123\nmore").domain("a.ke")
        self.assertEqual(str(c.exception), "x:Domain/get: transport ValueError")
        self.assertNotIn("KEY123", "".join(traceback.format_exception(c.exception)))


class StateTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.path = self.folder / "mail-link.json"
        self.logs = []
        clock = mock.patch.object(ml.time, "time", lambda: 1700000000.5)
        clock.start()
        self.addCleanup(clock.stop)
        self.aside = self.folder / "mail-link.json.corrupt.1700000000"

    def state(self):
        return ml.State(self.path, self.logs.append)

    def asides(self):
        return sorted(p.name for p in self.folder.iterdir() if ".corrupt." in p.name)

    def test_state_round_trip_and_corrupt_file(self):
        st = self.state()
        st.put("s", {"emailId": "e"})
        self.assertEqual(self.state().get("s"), {"emailId": "e"})
        self.path.write_text("{not json")
        self.assertIsNone(self.state().get("s"))
        self.assertTrue(self.aside.exists())
        self.assertEqual(self.aside.read_text(), "{not json")
        self.assertEqual(len(self.logs), 1)
        self.assertIn("mail-link.json.corrupt.1700000000", self.logs[0])

    def test_a_second_corrupt_file_never_overwrites_the_first(self):
        """Finding I4: each set-aside copy is kept."""
        for content in ("{first", "{second", "{third"):
            self.path.write_text(content)
            self.assertIsNone(self.state().get("s"))
        names = self.asides()
        self.assertEqual(len(names), 3)
        self.assertEqual(sorted((self.folder / n).read_text() for n in names),
                         ["{first", "{second", "{third"])
        self.assertTrue(all(n.startswith("mail-link.json.corrupt.1700000000") for n in names))

    def test_missing_file_is_empty_and_quiet(self):
        self.assertIsNone(self.state().get("s"))
        self.assertEqual((self.logs, list(self.folder.iterdir())), ([], []))

    def test_get_reads_the_file_every_time(self):
        reader = self.state()
        self.assertIsNone(reader.get("s"))
        self.state().put("s", {"retryAfter": 5.0})
        self.assertEqual(reader.get("s"), {"retryAfter": 5.0})

    def test_put_replaces_one_site_and_keeps_the_others(self):
        st = self.state()
        st.put("a", {"emailId": "1", "retryAfter": 5.0})
        st.put("b", {"pendingRevoke": [{"accountId": "h", "credentialId": "c"}]})
        st.put("a", {"emailId": "2"})
        self.assertEqual(st.get("a"), {"emailId": "2"})
        self.assertEqual(st.get("b"), {"pendingRevoke": [{"accountId": "h", "credentialId": "c"}]})
        self.assertEqual(list(self.folder.iterdir()), [self.path])  # no temp files left

    def test_invalid_content_is_set_aside(self):
        for content in (b"", b"[]", b"null", b'{"s": 5}', b'{"a": {}, "s": null}', b"\xff\xfe", b"[" * 100000):
            with self.subTest(content=content[:20]):
                self.path.write_bytes(content)
                self.assertIsNone(self.state().get("a"))
                self.assertFalse(self.path.exists())
                self.assertEqual(self.aside.read_bytes(), content)
                self.aside.unlink()

    def test_a_read_error_is_raised_and_the_file_is_left_where_it_is(self):
        """Finding I4: only invalid content is set aside. A file that cannot be read
        is an error for whoever needed it, and every record in it is kept."""
        self.path.mkdir()  # reading a directory fails on every platform
        st = self.state()
        for call in (lambda: st.get("s"), st.sites, lambda: st.put("s", {}),
                     lambda: st.remove("s")):
            with self.assertRaises(OSError):
                call()
        self.assertTrue(self.path.is_dir())
        self.assertEqual(self.asides(), [])

    def test_a_passing_read_error_loses_nothing(self):
        self.state().put("s", {"emailId": "e"})
        with mock.patch.object(pathlib.Path, "read_bytes", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(OSError):
                self.state().get("s")
        self.assertEqual(self.state().get("s"), {"emailId": "e"})
        self.assertEqual(self.asides(), [])

    def test_put_after_a_corrupt_file(self):
        self.path.write_text("{not json")
        self.state().put("s", {"emailId": "e"})
        self.assertEqual(self.state().get("s"), {"emailId": "e"})
        self.assertTrue(self.aside.exists())

    def test_a_file_that_cannot_be_moved_is_still_treated_as_empty(self):
        self.path.write_text("{not json")
        with mock.patch.object(ml.os, "replace", side_effect=OSError(13, "Permission denied")):
            self.assertIsNone(self.state().get("s"))
        self.assertEqual(len(self.logs), 1)
        self.assertIn("could not be moved", self.logs[0])

    def test_a_failed_write_leaves_the_old_file(self):
        st = self.state()
        st.put("s", {"emailId": "old"})
        with mock.patch.object(ml.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                st.put("s", {"emailId": "new"})
        self.assertEqual(st.get("s"), {"emailId": "old"})
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_put_creates_the_directory(self):
        self.path = self.folder / "murzak" / "mail-link.json"
        self.state().put("s", {"emailId": "e"})
        self.assertEqual(self.state().get("s"), {"emailId": "e"})

    def test_sites_lists_every_record(self):
        st = self.state()
        self.assertEqual(st.sites(), [])
        st.put("b", {})
        st.put("a", {"emailId": "e"})
        self.assertEqual(self.state().sites(), ["a", "b"])

    def test_remove_drops_one_record(self):
        st = self.state()
        st.put("a", {"emailId": "e"})
        st.put("b", {})
        st.remove("b")
        self.assertEqual(self.state().sites(), ["a"])
        self.assertEqual(st.get("a"), {"emailId": "e"})
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_removing_an_unknown_site_writes_nothing(self):
        self.state().remove("a")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_failed_remove_leaves_the_old_file(self):
        st = self.state()
        st.put("s", {"emailId": "old"})
        with mock.patch.object(ml.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                st.remove("s")
        self.assertEqual(st.get("s"), {"emailId": "old"})

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX only")
    def test_file_is_private(self):
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        for _ in range(2):  # new file, then a replaced one
            self.state().put("s", {"emailId": "e"})
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


class StalwartAccountExistsTest(unittest.TestCase):
    def test_account_exists_asks_for_the_account_list(self):
        s, fake = stalwart("account-get", "account-get")
        self.assertIs(s.account_exists("h"), True)
        self.assertIs(s.account_exists("nobody"), False)
        self.assertEqual(fake.bodies, [fixture("account-get-request")] * 2)

    def test_an_unreadable_list_is_an_error_not_an_absent_account(self):
        for body in ({}, reply("x:Account/get", {}),
                     {"methodResponses": [["error", {"type": "forbidden"}, "c0"]]}):
            with self.subTest(body=body):
                s, _ = stalwart(body)
                with self.assertRaises(ml.StalwartError):
                    s.account_exists("h")

    def test_a_blank_id_is_refused_before_any_request(self):
        s, fake = stalwart()
        with self.assertRaises(ml.StalwartError):
            s.account_exists("")
        self.assertEqual(fake.bodies, [])


# ------------------------------------------------------------------ the sweep --

SITE = "acme.erp.murzaktech.tech"
OTHER = "beta.erp.murzaktech.tech"
ACCOUNT = "WA-1"
OURS = f"murzak-erp:{SITE}"
SHARED_NOW = {"name": "Murzak POS", "emailId": SHARED}
ENTRY_C1 = {"accountId": "h", "credentialId": "c1"}
# What a domain write of the default order with app password c1 records first.
ATTEMPT_C1 = {"accountName": "Acme Traders", "emailId": "accounts@acme.co.ke",
              "accountId": "h", "credentialId": "c1"}


def mail_row(name="CO-1", web_account=ACCOUNT, status="Paid",
             creation="2026-01-01 00:00:00.000000", **fields):
    fields.setdefault("businessName", "Acme Traders")
    return row({"mailSetup": setup(**fields)}, name=name, status=status, creation=creation,
               web_account=web_account)


class FakeFrappe:
    def __init__(self):
        self.accounts = {ACCOUNT: dict(ACTIVE)}
        self.orders = [mail_row()]
        self.unreadable = set()

    def web_account(self, name):
        if name in self.unreadable:
            raise ml.ReadError("Web Account: http 503")
        return self.accounts[name]

    def mail_orders(self, web_account):
        if web_account in self.unreadable:
            raise ml.ReadError("Checkout Order: http 503")
        return [dict(r) for r in self.orders if r["web_account"] == web_account]


class FakeStalwart:
    """An in-memory mail server that counts the live app passwords."""

    def __init__(self):
        self.domain_name = "acme.co.ke"
        self.domain_id = "d-1"
        self.domain_description = "murzak-order:CO-1"
        self.more_domains = {}  # name -> {"id", "description"}
        self.mailboxes = {("d-1", "jane"): {"id": "h", "aliases": []}}
        self.creds = {}         # (account id, credential id) -> description
        self.created = 0
        self.last_secret = None
        self.calls = []
        self.failing = {}       # method -> how many more calls fail

    def fail(self, method, times=10 ** 6):
        self.failing[method] = times

    def _enter(self, method, *args):
        self.calls.append((method, *args))
        if self.failing.get(method, 0) > 0:
            self.failing[method] -= 1
            raise ml.StalwartError(f"{method}: http 500")

    def _mailbox(self, account_id):
        for mailbox in self.mailboxes.values():
            if mailbox["id"] == account_id:
                return mailbox
        raise ml.StalwartError("accountNotFound")

    def aliases(self, local_part):
        return self.mailboxes[(self.domain_id, local_part)]["aliases"]

    def changes(self):
        return [c for c in self.calls
                if c[0] in ("ensure_alias", "create_credential", "delete_credential")]

    def domain(self, name):
        self._enter("domain", name)
        if name == self.domain_name:
            return {"id": self.domain_id, "description": self.domain_description}
        return self.more_domains.get(name)

    def account(self, domain_id, local_part):
        self._enter("account", domain_id, local_part)
        found = self.mailboxes.get((domain_id, local_part.lower()))
        return None if found is None else {"id": found["id"], "aliases": {}}

    def account_exists(self, account_id):
        self._enter("account_exists", account_id)
        return any(m["id"] == account_id for m in self.mailboxes.values())

    def ensure_alias(self, account_id, domain_id, local_part):
        self._enter("ensure_alias", account_id, local_part)
        aliases = self._mailbox(account_id)["aliases"]
        if local_part not in aliases:
            aliases.append(local_part)

    def list_credentials(self, account_id):
        self._enter("list_credentials", account_id)
        self._mailbox(account_id)
        return [{"id": ident, "description": text}
                for (account, ident), text in self.creds.items() if account == account_id]

    def create_credential(self, account_id, description):
        self._enter("create_credential", account_id)
        self._mailbox(account_id)
        self.created += 1
        ident = f"c{self.created}"
        self.creds[(account_id, ident)] = description
        self.last_secret = f"app-secret-{self.created}"
        return ident, self.last_secret

    def delete_credential(self, account_id, credential_id):
        self._enter("delete_credential", account_id, credential_id)
        self._mailbox(account_id)
        self.creds.pop((account_id, credential_id), None)


class FakeSites:
    """Stores each site's default outgoing account."""

    def __init__(self):
        self.owners = [(SITE, ACCOUNT)]
        self.gone = set()
        self.default = {}
        self.errors = {}
        self.retired = []
        self.writes = []
        self.last_login = None
        self.fail = False         # domain writes fail
        self.fail_shared = False  # shared writes fail

    def tenant_sites(self):
        return list(self.owners)

    def dropped(self, names):
        return [name for name in names if name in self.gone]

    def status(self, sites):
        return {s: {"site": s, "error": self.errors[s]} if s in self.errors
                else {"site": s, "default": self.default.get(s)} for s in sites}

    def _write(self, site, name, address, retire):
        if self.fail_shared if address == SHARED else self.fail:
            raise ml.ApplyError("murzak-shop-mail exited 1")
        self.default[site] = {"name": name, "emailId": address}
        self.writes.append((site, address))
        if retire is not None:
            self.retired.append(retire)

    def apply_domain(self, site, *, name, address, login, password, retire=None):
        self.last_login = login
        self._write(site, name, address, retire)

    def apply_shared(self, site, *, retire=None):
        self._write(site, "Murzak POS", SHARED, retire)


class LinkCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state_path = pathlib.Path(folder.name) / "mail-link.json"
        self.logs = []
        self.clock = 1_000_000.0
        self.frappe = FakeFrappe()
        self.stalwart = FakeStalwart()
        self.sites = FakeSites()
        self.state = ml.State(self.state_path, self.logs.append)
        self.ctx = ml.Ctx(frappe=self.frappe, stalwart=self.stalwart, sites=self.sites,
                          state=self.state, shared_from=SHARED, now=lambda: self.clock,
                          log=self.logs.append)

    def link(self, site=SITE, account=ACCOUNT):
        return ml.link_site(self.ctx, site, account, self.sites.status([site])[site])

    def record(self, site=SITE):
        return self.state.get(site)

    def queue(self, *entries):
        """Add queued app password deletions to the site's record."""
        record = self.record() or {}
        record["pendingRevoke"] = list(entries)
        self.state.put(SITE, record)

    def put_calls_fail(self, from_call=1):
        """State.put raises from its from_call'th call on."""
        real, seen = self.state.put, []

        def put(site, record):
            seen.append(site)
            if len(seen) >= from_call:
                raise OSError(28, "No space left on device")
            real(site, record)

        return mock.patch.object(self.state, "put", put)

    def log_text(self):
        return "\n".join(self.logs)


class LinkSiteTest(LinkCase):
    def test_email_and_site_both_live(self):
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.sites.default[SITE]["emailId"], "accounts@acme.co.ke")
        self.assertEqual(self.sites.last_login, "jane@acme.co.ke")
        self.assertEqual(self.stalwart.aliases("jane"), ["accounts"])
        self.assertEqual(self.link(), "noop")
        self.assertEqual(len(self.stalwart.creds), 1)

    def test_success_is_recorded_without_the_secret(self):
        self.state.put(SITE, {"retryAfter": self.clock - 1})
        self.link()
        self.assertEqual(self.record(), {
            "accountName": "Acme Traders", "emailId": "accounts@acme.co.ke",
            "accountId": "h", "credentialId": "c1", "orderName": "CO-1"})
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})
        self.assertNotIn(self.stalwart.last_secret, self.state_path.read_text())

    def test_site_first_then_email(self):
        self.frappe.orders = []
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.sites.default[SITE]["emailId"], SHARED)
        self.assertEqual(self.stalwart.calls, [])
        self.assertEqual(self.link(), "noop")
        self.frappe.orders = [mail_row()]
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.sites.retired, ["Murzak POS"])

    def test_cancelled_order_falls_back_and_revokes(self):
        self.link()
        self.frappe.orders[0]["status"] = "Cancelled"
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.sites.retired, ["Acme Traders"])
        self.assertEqual(self.record(), {"emailId": SHARED})
        self.assertEqual(self.stalwart.aliases("jane"), ["accounts"])  # the alias stays

    def test_suspended_account_falls_back(self):
        self.link()
        self.frappe.accounts[ACCOUNT]["account_status"] = "Suspended"
        self.assertEqual(self.link(), "applied_shared")

    def test_an_order_that_is_not_live_is_never_used(self):
        for state in ("awaiting_payment", "paid", "provisioned", "needs_attention"):
            with self.subTest(state=state):
                self.frappe.orders = [mail_row(state=state)]
                self.assertIn(self.link(), ("applied_shared", "noop"))
                self.assertEqual(self.stalwart.creds, {})

    def test_existing_accounts_mailbox_gets_no_alias(self):
        self.stalwart.mailboxes[("d-1", "accounts")] = {"id": "k", "aliases": []}
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.sites.last_login, "accounts@acme.co.ke")
        self.assertEqual(self.stalwart.aliases("jane"), [])
        self.assertEqual(self.stalwart.aliases("accounts"), [])
        self.assertEqual(self.stalwart.creds, {("k", "c1"): OURS})

    def test_a_new_accounts_mailbox_takes_over_and_the_old_password_goes(self):
        self.link()
        self.stalwart.mailboxes[("d-1", "accounts")] = {"id": "k", "aliases": []}
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("k", "c2"): OURS})
        self.assertEqual(self.sites.retired, [])  # same account name, updated in place
        self.assertEqual(self.record()["accountId"], "k")
        self.assertNotIn("pendingRevoke", self.record())

    def test_a_changed_domain_and_name_retires_the_old_account(self):
        self.link()
        self.frappe.orders = [mail_row(name="CO-2", domain="acme.com", businessName="Acme Ltd")]
        self.stalwart.domain_name = "acme.com"
        self.stalwart.domain_description = "murzak-order:CO-2"
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.sites.retired, ["Acme Traders"])
        self.assertEqual(self.stalwart.creds, {("h", "c2"): OURS})

    def test_other_orders_domain_is_never_used(self):
        self.stalwart.domain_description = "murzak-order:SOMEONE-ELSE"
        self.stalwart.domain_id = "other"
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})

    def test_either_proof_of_ownership_is_enough(self):
        for description, domain_id in (("murzak-order:CO-1", "d-9"), ("something else", "d-1")):
            with self.subTest(description=description):
                self.setUp()
                self.stalwart.domain_description = description
                self.stalwart.domain_id = domain_id
                self.stalwart.mailboxes = {(domain_id, "jane"): {"id": "h", "aliases": []}}
                self.assertEqual(self.link(), "applied_domain")

    def test_the_oldest_of_two_qualifying_orders_wins_and_is_logged(self):
        self.frappe.orders.insert(0, mail_row(
            name="CO-2", domain="acme.com", creation="2026-02-01 00:00:00", stalwartDomainId="d-2"))
        self.stalwart.more_domains["acme.com"] = {"id": "d-2", "description": "murzak-order:CO-2"}
        self.stalwart.mailboxes[("d-2", "jane")] = {"id": "m", "aliases": []}
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.sites.default[SITE]["emailId"], "accounts@acme.co.ke")
        self.assertIn("CO-1", self.log_text())
        self.assertIn("2 mail orders qualify", self.log_text())

    def test_an_older_order_without_its_domain_is_passed_over(self):
        self.frappe.orders.append(mail_row(
            name="CO-0", domain="gone.co.ke", creation="2025-01-01 00:00:00", stalwartDomainId="d-0"))
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.record()["orderName"], "CO-1")
        self.assertNotIn("mail orders qualify", self.log_text())

    def test_a_vanished_mailbox_falls_back_to_the_shared_sender(self):
        self.link()
        self.stalwart.mailboxes = {}
        self.assertEqual(self.link(), "applied_shared")
        self.assertNotIn("pendingRevoke", self.record())  # the account is gone, nothing to delete

    def test_an_order_with_no_mailbox_uses_the_shared_sender(self):
        self.stalwart.mailboxes = {}
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.changes(), [])

    def test_stalwart_not_configured_gives_a_senderless_site_the_shared_sender(self):
        self.ctx.stalwart = None
        self.assertEqual(self.link(), "left")
        self.assertEqual(self.sites.writes, [(SITE, SHARED)])
        self.assertEqual((self.sites.retired, self.record()), ([], {}))
        self.assertIn("not configured", self.log_text())
        self.assertEqual(self.link(), "left")
        self.assertEqual(self.sites.writes, [(SITE, SHARED)])  # it has a sender now

    def test_stalwart_not_configured_leaves_a_site_with_any_sender(self):
        self.ctx.stalwart = None
        for current in (SHARED_NOW, {"name": "My Gmail", "emailId": "me@gmail.com"},
                        {"name": "Acme Traders", "emailId": "accounts@acme.co.ke"}):
            with self.subTest(current=current["name"]):
                self.sites.default[SITE] = dict(current)
                self.assertEqual(self.link(), "left")
                self.assertEqual((self.sites.writes, self.sites.default[SITE]), ([], current))
        self.assertIsNone(self.record())

    def test_stalwart_not_configured_and_no_shared_sender_writes_nothing(self):
        self.ctx.stalwart = None
        self.ctx.shared_from = None
        self.assertEqual(self.link(), "left")
        self.assertEqual((self.sites.writes, self.record()), ([], None))

    def test_stalwart_not_configured_reads_the_default_again_before_writing(self):
        self.ctx.stalwart = None
        first = self.sites.status([SITE])[SITE]
        own = {"name": "My Gmail", "emailId": "me@gmail.com"}
        self.sites.default[SITE] = dict(own)  # set after the pass began
        self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "left")
        self.assertEqual((self.sites.writes, self.sites.default[SITE]), ([], own))

    def test_stalwart_not_configured_and_a_failed_shared_write_is_only_logged(self):
        self.ctx.stalwart = None
        self.sites.fail_shared = True
        self.assertEqual(self.link(), "left")
        self.assertEqual(self.sites.writes, [])
        self.assertIn("could not give it the shared sender", self.log_text())

    def test_stalwart_not_configured_still_gives_others_the_shared_sender(self):
        self.ctx.stalwart = None
        self.frappe.orders = []
        self.assertEqual(self.link(), "applied_shared")

    def test_old_password_is_kept_for_later_without_stalwart(self):
        self.link()
        self.ctx.stalwart = None
        self.frappe.orders = []
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.record()["pendingRevoke"], [ENTRY_C1])
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.record()["pendingRevoke"], [ENTRY_C1])
        self.ctx.stalwart = self.stalwart
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {})
        self.assertNotIn("pendingRevoke", self.record())

    def test_no_shared_config_leaves_lapsed_site_and_credential(self):
        self.link()
        self.ctx.shared_from = None
        self.frappe.orders[0]["status"] = "Cancelled"
        self.assertEqual(self.link(), "left")
        self.assertEqual(len(self.stalwart.creds), 1)

    def test_a_customers_own_sender_is_never_replaced(self):
        own = {"name": "My Gmail", "emailId": "me@gmail.com"}
        for orders in ([mail_row()], []):
            with self.subTest(orders=len(orders)):
                self.frappe.orders = orders
                self.sites.default[SITE] = dict(own)
                self.assertEqual(self.link(), "skipped_customer")
                self.assertEqual(self.sites.default[SITE], own)
        self.assertEqual((self.sites.writes, self.stalwart.changes()), ([], []))
        self.assertIsNone(self.record())

    def test_failed_write_keeps_no_credential_and_backs_off(self):
        self.sites.fail = True
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record()["retryAfter"], self.clock + 1800)
        self.assertEqual(self.link(), "backoff")
        self.assertEqual(self.stalwart.created, 1)
        self.clock += 1801
        self.sites.fail = False
        self.assertEqual(self.link(), "applied_domain")
        self.assertNotIn("retryAfter", self.record())

    def test_failed_refresh_keeps_the_record_of_what_the_site_uses(self):
        self.link()
        self.stalwart.creds.clear()
        self.sites.fail = True
        self.assertEqual(self.link(), "failed")
        kept = self.record()
        self.assertEqual((kept["accountName"], kept["emailId"]),
                         ("Acme Traders", "accounts@acme.co.ke"))
        self.clock += 1801
        self.sites.fail = False
        self.assertEqual(self.link(), "applied_domain")

    def test_failed_shared_write_backs_off_and_keeps_the_credential(self):
        self.link()
        self.frappe.orders = []
        self.sites.fail_shared = True
        self.assertEqual(self.link(), "failed")
        self.assertEqual(len(self.stalwart.creds), 1)
        self.assertEqual(self.link(), "backoff")
        self.clock += 1801
        self.sites.fail_shared = False
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record(), {"emailId": SHARED})

    def test_dropped_credential_is_recreated(self):
        self.link()
        self.stalwart.creds.clear()
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(len(self.stalwart.creds), 1)
        # The dropped one is not queued: there is nothing left to delete.
        self.assertNotIn("pendingRevoke", self.record())
        self.assertEqual(self.link(), "noop")

    def test_a_reused_id_that_belongs_to_another_site_is_not_ours(self):
        self.link()
        self.stalwart.creds = {("h", "c1"): f"murzak-erp:{OTHER}"}
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds[("h", "c1")], f"murzak-erp:{OTHER}")
        self.assertEqual(len(self.stalwart.creds), 2)

    def test_failed_revoke_is_retried(self):
        self.link()
        self.frappe.orders[0]["status"] = "Cancelled"
        self.stalwart.fail("delete_credential", 1)
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(len(self.stalwart.creds), 1)
        self.assertEqual(self.record()["pendingRevoke"], [ENTRY_C1])
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {})
        self.assertNotIn("pendingRevoke", self.record())

    def test_unreadable_frappe_or_stalwart_leaves_site(self):
        breakages = {"frappe": lambda: self.frappe.unreadable.add(ACCOUNT)}
        for method in ("domain", "account", "list_credentials"):
            breakages[method] = lambda method=method: self.stalwart.fail(method)
        for name, breakage in breakages.items():
            with self.subTest(broken=name):
                self.setUp()
                self.sites.default[SITE] = dict(SHARED_NOW)
                breakage()
                self.assertEqual(self.link(), "failed")
                self.assertEqual(self.sites.default[SITE], SHARED_NOW)
                self.assertEqual((self.sites.writes, self.stalwart.changes()), ([], []))
                self.assertEqual(self.stalwart.creds, {})
                self.assertIsNone(self.record())  # a failed read does not start a back-off

    def test_unreadable_site_status_is_a_failure(self):
        statuses = (None, {"site": SITE, "error": "OperationalError: gone"}, {}, {"site": SITE},
                    {"site": SITE, "default": "acme"}, {"site": SITE, "default": {"name": "x"}})
        for status in statuses:
            with self.subTest(status=status):
                self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, status), "failed")
        self.assertEqual((self.sites.writes, self.stalwart.changes()), ([], []))
        self.assertIn("OperationalError: gone", self.log_text())

    def test_lost_state_never_touches_unproven_sender(self):
        self.link()
        self.state_path.unlink()
        self.assertEqual(self.link(), "skipped_customer")

    def test_password_never_logged(self):
        self.link()
        self.assertNotIn(self.stalwart.last_secret, self.log_text())

    def test_an_unexpected_error_text_is_never_logged(self):
        def explode(site, *, password, **kw):
            raise RuntimeError(f"could not log in with {password}")

        self.sites.apply_domain = explode
        self.assertEqual(self.link(), "failed")
        self.assertIn("RuntimeError", self.log_text())
        self.assertNotIn(self.stalwart.last_secret, self.log_text())
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.link(), "backoff")

    def test_bad_data_for_one_account_is_only_a_failure(self):
        self.frappe.accounts[ACCOUNT] = {"selected_services": ["not a row"]}
        self.assertEqual(self.link(), "failed")

    def test_odd_record_values_do_not_stop_the_site(self):
        self.state.put(SITE, {"retryAfter": "soon", "pendingRevoke": "c1", "credentialId": ["c"]})
        self.assertEqual(self.link(), "applied_domain")
        self.assertNotIn("pendingRevoke", self.record())


class BackOffRulingTest(LinkCase):
    """Ruling (a): any failure while applying backs off, and app passwords never pile up."""

    def test_a_mail_server_failure_while_applying_backs_off(self):
        for method in ("ensure_alias", "create_credential"):
            with self.subTest(method=method):
                self.setUp()
                self.sites.default[SITE] = dict(SHARED_NOW)
                self.stalwart.fail(method, 1)
                self.assertEqual(self.link(), "failed")
                self.assertEqual(self.record(), {"retryAfter": self.clock + 1800})
                self.assertEqual((self.sites.writes, self.stalwart.creds), ([], {}))
                self.assertEqual(self.link(), "backoff")

    def test_a_stray_that_cannot_be_deleted_backs_off_before_creating(self):
        self.stalwart.creds[("h", "x1")] = OURS
        self.stalwart.fail("delete_credential", 1)
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.stalwart.created, 0)
        self.assertEqual(self.link(), "backoff")

    def test_lost_create_replies_do_not_pile_up(self):
        real = self.stalwart.create_credential

        def reply_lost(account_id, description):
            real(account_id, description)
            raise ml.StalwartError("x:AppPassword/set: transport TimeoutError")

        self.stalwart.create_credential = reply_lost
        for _ in range(4):
            self.assertEqual(self.link(), "failed")
            self.assertEqual(len(self.stalwart.creds), 1)
            self.clock += 1801
        self.stalwart.create_credential = real
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("h", "c5"): OURS})

    def test_strays_go_before_creating_but_the_recorded_one_and_others_stay(self):
        self.link()
        self.sites.default[SITE] = dict(SHARED_NOW)  # set back by hand
        self.stalwart.creds.update({
            ("h", "x1"): OURS, ("h", "x2"): f"murzak-erp:{OTHER}", ("h", "x3"): "Jane's phone"})
        self.stalwart.calls.clear()
        self.sites.fail = True
        self.assertEqual(self.link(), "failed")
        self.assertEqual(sorted(i for _, i in self.stalwart.creds), ["c1", "x2", "x3"])
        changed = [c for c in self.stalwart.changes() if c[0] != "ensure_alias"]
        self.assertEqual(changed, [("delete_credential", "h", "x1"), ("create_credential", "h"),
                                   ("delete_credential", "h", "c2")])
        self.clock += 1801
        self.sites.fail = False
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(sorted(i for _, i in self.stalwart.creds), ["c3", "x2", "x3"])

    def test_a_new_credential_that_cannot_be_deleted_is_queued(self):
        self.sites.fail = True
        self.stalwart.fail("delete_credential", 1)
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.record(),
                         {"pendingRevoke": [ENTRY_C1], "retryAfter": self.clock + 1800,
                          "attempt": ATTEMPT_C1})
        self.assertEqual(self.link(), "backoff")  # the retry still runs while backing off
        self.assertEqual(self.stalwart.creds, {})
        self.assertNotIn("pendingRevoke", self.record())

    def test_a_failed_tidy_up_after_success_does_not_undo_it(self):
        self.link()
        self.stalwart.mailboxes[("d-1", "accounts")] = {"id": "k", "aliases": []}
        real = self.stalwart.list_credentials

        def lists_only_before_the_write(account_id):
            if self.sites.last_login == "accounts@acme.co.ke":
                raise ml.StalwartError("x:AppPassword/get: http 500")
            return real(account_id)

        self.stalwart.list_credentials = lists_only_before_the_write
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.record()["pendingRevoke"], [ENTRY_C1])
        self.assertNotIn("retryAfter", self.record())
        self.stalwart.list_credentials = real
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {("k", "c2"): OURS})


class PendingRevokeRulingTest(LinkCase):
    """Ruling (b): a queued deletion never decides a site's result."""

    OLD = {"accountId": "h", "credentialId": "old"}

    def setUp(self):
        super().setUp()
        self.stalwart.creds[("h", "old")] = OURS

    def test_a_failure_does_not_change_the_result_or_block_the_apply(self):
        self.stalwart.mailboxes[("d-9", "old")] = {"id": "z", "aliases": []}
        self.stalwart.creds = {("z", "q"): OURS}
        entry = {"accountId": "z", "credentialId": "q"}
        self.queue(entry)
        real = self.stalwart.delete_credential

        def refuse_z(account_id, credential_id):
            if account_id == "z":
                raise ml.StalwartError("x:AppPassword/set: forbidden")
            real(account_id, credential_id)

        self.stalwart.delete_credential = refuse_z
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.record()["pendingRevoke"], [entry])
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.record()["pendingRevoke"], [entry])

    def test_a_deleted_mailbox_drops_the_entry(self):
        self.queue({"accountId": "gone", "credentialId": "q"})
        self.frappe.orders = []
        self.assertEqual(self.link(), "applied_shared")
        self.assertNotIn("pendingRevoke", self.record())
        self.assertIn(("account_exists", "gone"), self.stalwart.calls)

    def test_an_unreadable_account_list_keeps_the_entry(self):
        entry = {"accountId": "gone", "credentialId": "q"}
        self.queue(entry)
        self.stalwart.fail("account_exists")
        self.frappe.orders = []
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.record()["pendingRevoke"], [entry])
        self.assertEqual(self.link(), "noop")

    def test_the_retry_runs_even_when_the_site_cannot_be_read(self):
        self.queue(self.OLD)
        self.sites.errors[SITE] = "OperationalError: gone"
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record(), {})


class StateErrorRulingTest(LinkCase):
    """Ruling (c): the state file is proven writable before anything is changed."""

    def test_the_record_is_written_before_the_first_change(self):
        seen = []
        real = self.stalwart.ensure_alias

        def check(*args):
            seen.append(self.record())
            real(*args)

        self.stalwart.ensure_alias = check
        self.link()
        self.assertEqual(seen, [{}])

    def test_an_unwritable_state_file_changes_nothing(self):
        for orders in ([mail_row()], []):
            with self.subTest(orders=len(orders)):
                self.frappe.orders = orders
                with self.put_calls_fail():
                    self.assertEqual(self.link(), "failed")
                self.assertEqual((self.sites.writes, self.stalwart.changes()), ([], []))
        self.assertIn("state file", self.log_text())

    def test_an_unwritable_state_file_stops_a_queued_deletion(self):
        self.queue({"accountId": "h", "credentialId": "old"})
        self.stalwart.creds[("h", "old")] = OURS
        with self.put_calls_fail():
            self.assertEqual(self.link(), "failed")
        self.assertEqual((self.sites.writes, self.stalwart.changes()), ([], []))

    def test_a_quiet_pass_does_not_write(self):
        self.link()
        with self.put_calls_fail():
            self.assertEqual(self.link(), "noop")

    def test_a_save_lost_after_the_site_was_written_is_loud(self):
        for orders, address in (([mail_row()], "accounts@acme.co.ke"), ([], SHARED)):
            with self.subTest(address=address):
                self.setUp()
                self.frappe.orders = orders
                with self.put_calls_fail(from_call=2 if orders == [] else 3):
                    self.assertEqual(self.link(), "failed")
                self.assertEqual(self.sites.default[SITE]["emailId"], address)
                (warning,) = [line for line in self.logs if "WARNING" in line]
                self.assertIn(SITE, warning)
                self.assertIn(address, warning)
                self.assertNotIn("app-secret", self.log_text())

    def test_a_credential_in_use_survives_a_lost_save(self):
        with self.put_calls_fail(from_call=3):
            self.link()
        self.assertEqual(len(self.stalwart.creds), 1)
        # Finding I2: the attempt saved before the write still identifies it.
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.record()["credentialId"], "c1")

    def test_a_failed_save_while_backing_off_is_only_a_failure(self):
        self.sites.fail = True
        with self.put_calls_fail(from_call=3):
            self.assertEqual(self.link(), "failed")
        self.assertEqual((self.sites.writes, self.stalwart.creds), ([], {}))

    def test_a_state_read_error_fails_only_that_site(self):
        self.frappe.accounts["WA-2"] = dict(ACTIVE)
        self.sites.owners = [(SITE, ACCOUNT), (OTHER, "WA-2")]
        real = self.state.get

        def get(site):
            if site == SITE:
                raise OSError(5, "Input/output error")
            return real(site)

        with mock.patch.object(self.state, "get", get):
            self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.sites.writes, [(OTHER, SHARED)])


class CredentialProofRulingTest(LinkCase):
    """Ruling (d): an app password is this site's only while its id and name both say so."""

    def setUp(self):
        super().setUp()
        self.link()  # ("h", "c1")
        self.stalwart.calls.clear()

    def test_a_dropped_id_is_forgotten_even_if_the_apply_then_fails(self):
        self.stalwart.creds.clear()
        self.sites.fail = True
        self.assertEqual(self.link(), "failed")
        self.assertNotIn("credentialId", self.record())
        self.assertNotIn("accountId", self.record())
        self.assertEqual(self.record()["accountName"], "Acme Traders")

    def test_an_id_now_naming_another_password_is_forgotten_and_left_alone(self):
        self.stalwart.creds = {("h", "c1"): "Jane's phone"}
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("h", "c1"): "Jane's phone", ("h", "c2"): OURS})
        self.assertNotIn("pendingRevoke", self.record())

    def test_a_queued_id_that_is_not_ours_is_dropped_without_a_delete(self):
        for description in (None, "Jane's phone", f"murzak-erp:{OTHER}"):
            with self.subTest(description=description):
                if description:
                    self.stalwart.creds[("h", "q")] = description
                self.queue({"accountId": "h", "credentialId": "q"})
                self.assertEqual(self.link(), "noop")
                self.assertEqual(self.stalwart.changes(), [])
                self.assertNotIn("pendingRevoke", self.record())

    def test_the_credential_in_use_is_never_deleted_by_a_stale_entry(self):
        self.queue(ENTRY_C1)
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})
        self.assertNotIn("pendingRevoke", self.record())


class DroppedSiteRulingTest(LinkCase):
    """Ruling (e): a site removed from the bench loses its app passwords and its record."""

    def setUp(self):
        super().setUp()
        self.link()  # SITE holds ("h", "c1")
        self.sites.owners = []
        self.sites.gone = {SITE}

    def test_its_password_is_deleted_and_its_record_removed(self):
        self.assertEqual(ml.sweep(self.ctx), 0)
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.state.sites(), [])
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke")])  # no new write

    def test_queued_passwords_go_too_and_nobody_elses(self):
        self.queue({"accountId": "h", "credentialId": "x1"})
        self.stalwart.creds.update({("h", "x1"): OURS, ("h", "x3"): "Jane's phone"})
        ml.sweep(self.ctx)
        self.assertEqual(self.stalwart.creds, {("h", "x3"): "Jane's phone"})
        self.assertIsNone(self.record())

    def test_a_failed_revoke_keeps_the_record_for_the_next_pass(self):
        self.stalwart.fail("delete_credential", 1)
        self.assertEqual(ml.sweep(self.ctx), 0)
        self.assertEqual(self.record()["pendingRevoke"], [ENTRY_C1])
        self.assertEqual(len(self.stalwart.creds), 1)
        ml.sweep(self.ctx)
        self.assertEqual(self.stalwart.creds, {})
        self.assertIsNone(self.record())

    def test_a_reused_id_is_left_alone_and_the_record_goes(self):
        self.stalwart.creds = {("h", "c1"): f"murzak-erp:{OTHER}"}
        ml.sweep(self.ctx)
        self.assertEqual(self.stalwart.creds, {("h", "c1"): f"murzak-erp:{OTHER}"})
        self.assertIsNone(self.record())

    def test_a_deleted_mailbox_does_not_keep_the_record(self):
        self.stalwart.mailboxes = {}
        ml.sweep(self.ctx)
        self.assertIsNone(self.record())

    def test_without_stalwart_the_record_waits(self):
        before = self.record()
        self.ctx.stalwart = None
        self.assertEqual(ml.sweep(self.ctx), 0)
        self.assertEqual(self.record(), before)

    def test_a_record_with_no_password_is_simply_removed(self):
        self.ctx.stalwart = None
        for record in ({"emailId": SHARED}, {"retryAfter": 1.0}, {}):
            with self.subTest(record=record):
                self.state.put(SITE, record)
                ml.sweep(self.ctx)
                self.assertIsNone(self.record())

    def test_a_site_not_reported_dropped_keeps_everything(self):
        self.sites.gone = set()
        ml.sweep(self.ctx)
        self.assertEqual(len(self.stalwart.creds), 1)
        self.assertIsNotNone(self.record())

    def test_an_unwritable_state_file_deletes_nothing(self):
        self.stalwart.calls.clear()
        with self.put_calls_fail():
            self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.stalwart.changes(), [])

    def test_one_failing_record_does_not_stop_the_others(self):
        self.state.put(OTHER, {"emailId": SHARED})
        self.sites.gone = {SITE, OTHER}
        real = self.state.get

        def get(site):
            if site == SITE:
                raise OSError(5, "Input/output error")
            return real(site)

        with mock.patch.object(self.state, "get", get):
            self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.state.sites(), [SITE])


class LeftoverCredentialRulingTest(LinkCase):
    """Ruling (f): a site already on the shared sender keeps no app password."""

    def setUp(self):
        super().setUp()
        self.link()  # ("h", "c1")
        self.frappe.orders = []
        self.sites.default[SITE] = dict(SHARED_NOW)
        self.stalwart.calls.clear()

    def test_it_is_revoked_on_a_quiet_pass(self):
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {})
        for key in ("accountId", "credentialId", "pendingRevoke"):
            self.assertNotIn(key, self.record())
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke")])

    def test_a_failed_revoke_stays_queued_and_the_result_stands(self):
        self.stalwart.fail("delete_credential", 1)
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.record()["pendingRevoke"], [ENTRY_C1])
        self.assertNotIn("credentialId", self.record())
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {})

    def test_nothing_is_deleted_if_the_state_cannot_be_written(self):
        with self.put_calls_fail():
            self.assertEqual(self.link(), "failed")
        self.assertEqual(self.stalwart.changes(), [])


class SweepTest(LinkCase):
    def setUp(self):
        super().setUp()
        self.frappe.accounts["WA-2"] = dict(ACTIVE)
        self.sites.owners = [(SITE, ACCOUNT), (OTHER, "WA-2")]

    def test_sweep_links_every_site(self):
        self.assertEqual(ml.sweep(self.ctx), 0)
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke"), (OTHER, SHARED)])
        self.assertEqual(ml.sweep(self.ctx), 0)
        self.assertEqual(len(self.sites.writes), 2)

    def test_sweep_continues_after_one_failure(self):
        self.sites.default[SITE] = dict(SHARED_NOW)
        self.frappe.unreadable.add(ACCOUNT)
        self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.sites.writes, [(OTHER, SHARED)])

    def test_an_unexpected_error_does_not_stop_the_sweep(self):
        self.sites.default[SITE] = dict(SHARED_NOW)
        del self.frappe.accounts[ACCOUNT]  # KeyError from the fake
        self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.sites.writes, [(OTHER, SHARED)])

    def test_a_site_missing_from_the_status_report_fails_alone(self):
        real = self.sites.status
        self.sites.status = lambda sites: {OTHER: real([OTHER])[OTHER]}
        self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.sites.writes, [(OTHER, SHARED)])

    def test_a_state_file_unreadable_for_the_cleanup_fails_only_the_cleanup(self):
        """Finding I4: a read error while listing records for dropped-site cleanup."""
        with mock.patch.object(self.state, "sites", side_effect=OSError(5, "Input/output error")):
            self.assertEqual(ml.sweep(self.ctx), 1)
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke"), (OTHER, SHARED)])
        self.assertIn("state file", self.log_text())
        self.assertIn("sweep done", self.log_text())

    def test_status_is_asked_once_for_all_sites_and_again_only_before_a_write(self):
        asked = []
        real = self.sites.status
        self.sites.status = lambda sites: asked.append(sites) or real(sites)
        ml.sweep(self.ctx)
        self.assertEqual(asked, [[SITE, OTHER], [SITE], [OTHER]])
        asked.clear()
        ml.sweep(self.ctx)  # nothing to write
        self.assertEqual(asked, [[SITE, OTHER]])


class SenderlessSiteRulingTest(LinkCase):
    """Ruling (g): a failed pass does not leave a site without any sender."""

    READS = ("frappe", "domain", "account", "list_credentials")
    FAILURES = READS + ("ensure_alias", "create_credential", "write")

    def break_(self, what):
        if what == "frappe":
            self.frappe.unreadable.add(ACCOUNT)
        elif what == "write":
            self.sites.fail = True
        else:
            self.stalwart.fail(what)

    def test_a_failed_domain_write_gives_the_shared_sender_and_still_backs_off(self):
        self.sites.fail = True
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.sites.writes, [(SITE, SHARED)])
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record(), {"retryAfter": self.clock + 1800, "attempt": ATTEMPT_C1})
        self.assertEqual(self.link(), "backoff")
        self.assertEqual((self.stalwart.created, self.sites.writes), (1, [(SITE, SHARED)]))
        self.clock += 1801
        self.sites.fail = False
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.sites.default[SITE]["emailId"], "accounts@acme.co.ke")
        self.assertEqual(self.sites.retired, ["Murzak POS"])

    def test_every_kind_of_failure_gives_the_shared_sender(self):
        for what in self.FAILURES:
            with self.subTest(broken=what):
                self.setUp()
                self.break_(what)
                self.assertEqual(self.link(), "failed")
                self.assertEqual(self.sites.writes, [(SITE, SHARED)])
                self.assertEqual(self.sites.retired, [])
                self.assertEqual(self.stalwart.creds, {})
                # Only a failed change starts the 30 minute wait.
                self.assertEqual("retryAfter" in self.record(), what not in self.READS)

    def test_a_site_with_a_sender_is_left_alone(self):
        for current in (SHARED_NOW, {"name": "My Gmail", "emailId": "me@gmail.com"}):
            for what in self.READS:
                with self.subTest(broken=what, current=current["name"]):
                    self.setUp()
                    self.sites.default[SITE] = dict(current)
                    self.break_(what)
                    self.assertEqual(self.link(), "failed")
                    self.assertEqual((self.sites.writes, self.sites.default[SITE]), ([], current))
        for what in self.FAILURES:
            with self.subTest(broken=what):
                self.setUp()
                self.sites.default[SITE] = dict(SHARED_NOW)
                self.break_(what)
                self.assertEqual(self.link(), "failed")
                self.assertEqual((self.sites.writes, self.sites.default[SITE]), ([], SHARED_NOW))

    def test_without_a_shared_sender_nothing_changes(self):
        for what in self.FAILURES:
            with self.subTest(broken=what):
                self.setUp()
                self.ctx.shared_from = None
                self.break_(what)
                self.assertEqual(self.link(), "failed")
                self.assertEqual(self.sites.writes, [])

    def test_an_unwritable_state_file_wins(self):
        self.break_("frappe")
        with self.put_calls_fail():
            self.assertEqual(self.link(), "failed")
        self.assertEqual(self.sites.writes, [])
        self.assertIn("Web Account: http 503", self.log_text())

    def test_no_shared_sender_while_backing_off(self):
        self.state.put(SITE, {"retryAfter": self.clock + 60})
        self.assertEqual(self.link(), "backoff")
        self.assertEqual(self.sites.writes, [])

    def test_a_failed_shared_write_is_not_tried_twice(self):
        attempts = []

        def refuse(site, *, retire=None):
            attempts.append(site)
            raise ml.ApplyError("murzak-shop-mail exited 1")

        self.sites.apply_shared = refuse
        self.frappe.orders = []
        self.assertEqual(self.link(), "failed")
        self.assertEqual(attempts, [SITE])

    def test_a_failing_fallback_is_only_logged(self):
        self.sites.fail = self.sites.fail_shared = True
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.sites.writes, [])
        self.assertEqual(self.record(), {"retryAfter": self.clock + 1800, "attempt": ATTEMPT_C1})
        self.assertIn("could not give it the shared sender", self.log_text())
        self.assertEqual(self.link(), "backoff")


class FreshReadRulingTest(LinkCase):
    """Ruling (h): the default is read again immediately before any sender write."""

    OWN = {"name": "My Gmail", "emailId": "me@gmail.com"}
    MINE = {"name": "Acme Traders", "emailId": "accounts@acme.co.ke"}

    def pass_after(self, change):
        """One pass whose first status read is taken before `change` happens."""
        first = self.sites.status([SITE])[SITE]
        change()
        return ml.link_site(self.ctx, SITE, ACCOUNT, first)

    def becomes(self, default):
        return lambda: self.sites.default.update({SITE: dict(default)})

    def unreadable(self):
        self.sites.errors[SITE] = "OperationalError: gone"

    def test_a_customers_new_sender_stops_the_domain_write(self):
        self.assertEqual(self.pass_after(self.becomes(self.OWN)), "skipped_customer")
        self.assertEqual((self.sites.writes, self.sites.default[SITE]), ([], self.OWN))
        self.assertEqual(self.stalwart.creds, {})  # the new app password is not kept
        self.assertEqual(self.record(), {})

    def test_a_customers_new_sender_stops_the_shared_write(self):
        self.frappe.orders = []
        self.assertEqual(self.pass_after(self.becomes(self.OWN)), "skipped_customer")
        self.assertEqual((self.sites.writes, self.sites.default[SITE]), ([], self.OWN))

    def test_a_site_already_back_on_shared_is_not_written_and_keeps_no_password(self):
        self.link()
        self.frappe.orders = []
        self.assertEqual(self.pass_after(self.becomes(SHARED_NOW)), "noop")
        self.assertEqual(len(self.sites.writes), 1)  # only the first, domain, write
        self.assertEqual(self.stalwart.creds, {})

    def test_a_site_already_back_on_its_domain_is_not_written(self):
        self.link()
        self.sites.default[SITE] = dict(SHARED_NOW)
        self.assertEqual(self.pass_after(self.becomes(self.MINE)), "noop")
        self.assertEqual(len(self.sites.writes), 1)
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})

    def test_a_change_that_still_calls_for_the_write_retires_the_new_default(self):
        self.assertEqual(self.pass_after(self.becomes(SHARED_NOW)), "applied_domain")
        self.assertEqual(self.sites.retired, ["Murzak POS"])

    def test_an_unused_password_that_cannot_be_deleted_is_remembered(self):
        self.stalwart.fail("delete_credential", 1)
        self.assertEqual(self.pass_after(self.becomes(self.OWN)), "skipped_customer")
        self.assertEqual(self.record(), {"pendingRevoke": [ENTRY_C1]})

    def test_an_unreadable_second_read_writes_nothing(self):
        for orders in ([mail_row()], []):
            with self.subTest(orders=len(orders)):
                self.setUp()
                self.frappe.orders = orders
                self.assertEqual(self.pass_after(self.unreadable), "failed")
                self.assertEqual((self.sites.writes, self.stalwart.creds), ([], {}))
                self.assertEqual(self.record(), {})  # a failed read starts no back-off
                self.assertIn("OperationalError: gone", self.log_text())

    def test_the_shared_fallback_reads_the_default_again(self):
        for name, change in (("own", self.becomes(self.OWN)), ("unreadable", self.unreadable)):
            with self.subTest(change=name):
                self.setUp()
                self.frappe.unreadable.add(ACCOUNT)
                self.assertEqual(self.pass_after(change), "failed")
                self.assertEqual(self.sites.writes, [])

    def events(self):
        seen = []

        def record(owner, method):
            real = getattr(owner, method)

            def call(*args, **kw):
                seen.append(method)
                return real(*args, **kw)

            setattr(owner, method, call)

        for owner, method in ((self.sites, "status"), (self.sites, "apply_domain"),
                              (self.sites, "apply_shared"), (self.stalwart, "create_credential")):
            record(owner, method)
        return seen

    def test_the_second_read_comes_immediately_before_each_write(self):
        seen = self.events()
        self.link()
        self.assertEqual(seen, ["status", "create_credential", "status", "apply_domain"])
        seen.clear()
        self.frappe.orders = []
        self.link()
        self.assertEqual(seen, ["status", "status", "apply_shared"])
        seen.clear()
        self.setUp()
        seen = self.events()
        self.frappe.unreadable.add(ACCOUNT)
        self.link()
        self.assertEqual(seen, ["status", "status", "apply_shared"])

    def test_a_pass_that_writes_nothing_reads_once(self):
        self.link()
        seen = self.events()
        self.assertEqual(self.link(), "noop")
        self.assertEqual(seen, ["status"])


class LandedWriteRulingTest(LinkCase):
    """A write can save on the site and still report failure: the default read
    afterwards decides, when it is able to."""

    MINE = {"name": "Acme Traders", "emailId": "accounts@acme.co.ke"}
    ERROR = "murzak-shop-mail did not finish: TimeoutExpired"

    def failing(self, method="apply_domain", lands=True, unreadable=0):
        """Make `method` report failure, having saved or not, and then make the
        next `unreadable` status reads fail. Returns the way to undo it."""
        write = getattr(self.sites, method)
        status = self.sites.status
        broken = []

        def reads(sites):
            if broken:
                broken.pop()
                return {s: {"site": s, "error": "OperationalError: gone"} for s in sites}
            return status(sites)

        def fails(site, **kw):
            if lands:
                write(site, **kw)
            broken.extend([None] * unreadable)
            raise ml.ApplyError(self.ERROR)

        self.sites.status = reads
        setattr(self.sites, method, fails)

        def undo():
            self.sites.status = status
            setattr(self.sites, method, write)
            broken.clear()

        return undo

    def read(self):
        """The first read of a pass, taken while status works."""
        return self.sites.status([SITE])[SITE]

    def test_a_landed_domain_write_keeps_its_password_and_is_recorded(self):
        undo = self.failing()
        self.assertEqual(self.link(), "applied_domain")
        undo()
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})
        self.assertEqual(self.record(), {
            "accountName": "Acme Traders", "emailId": "accounts@acme.co.ke",
            "accountId": "h", "credentialId": "c1", "orderName": "CO-1"})
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke")])  # no fallback
        self.assertIn("reported failure", self.log_text())
        self.assertIn(self.ERROR, self.log_text())
        self.assertNotIn("app-secret", self.log_text())
        self.assertEqual(self.link(), "noop")

    def test_a_landed_write_over_the_shared_sender_also_counts(self):
        self.sites.default[SITE] = dict(SHARED_NOW)
        undo = self.failing()
        self.assertEqual(self.link(), "applied_domain")
        undo()
        self.assertEqual(len(self.stalwart.creds), 1)
        self.assertEqual(self.link(), "noop")

    def test_a_landed_write_releases_the_password_it_replaced(self):
        self.link()
        self.stalwart.mailboxes[("d-1", "accounts")] = {"id": "k", "aliases": []}
        self.frappe.orders = [mail_row(businessName="Acme Ltd")]
        self.failing()
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("k", "c2"): OURS})

    def test_a_match_that_was_there_before_the_write_proves_nothing(self):
        self.link()
        self.stalwart.creds.clear()  # the owner reset the mailbox password
        undo = self.failing()
        self.assertEqual(self.link(), "failed")
        undo()
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record()["emailId"], "accounts@acme.co.ke")
        self.assertEqual(self.record()["retryAfter"], self.clock + 1800)
        self.clock += 1801
        self.assertEqual(self.link(), "applied_domain")  # the old record still proves it
        self.assertEqual(len(self.stalwart.creds), 1)

    def test_a_match_from_before_is_discarded_even_if_the_read_then_fails(self):
        self.link()
        self.stalwart.creds.clear()
        first = self.read()
        self.failing(unreadable=5)
        self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "failed")
        self.assertEqual(self.stalwart.creds, {})

    def test_a_write_that_did_not_land_is_discarded(self):
        self.sites.default[SITE] = dict(SHARED_NOW)
        self.failing(lands=False)
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record(), {"retryAfter": self.clock + 1800, "attempt": ATTEMPT_C1})

    def test_the_same_address_under_another_name_is_not_proof(self):
        def renamed(site, **kw):
            self.sites.default[site] = {"name": "Theirs", "emailId": "accounts@acme.co.ke"}
            raise ml.ApplyError(self.ERROR)

        self.sites.apply_domain = renamed
        self.assertEqual(self.link(), "failed")
        self.assertEqual(self.stalwart.creds, {})

    def test_an_unreadable_result_keeps_the_password_and_claims_nothing(self):
        first = self.read()
        self.failing(unreadable=5)
        self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "failed")
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})
        self.assertEqual(self.record(), {"retryAfter": self.clock + 1800, "attempt": ATTEMPT_C1})
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke")])  # no fallback

    def test_if_it_had_landed_the_password_survives_later_passes(self):
        undo = self.failing(unreadable=1)
        self.assertEqual(self.link(), "failed")
        undo()
        # The fallback's read shows the domain sender, so nothing is written over it.
        self.assertEqual(self.sites.writes, [(SITE, "accounts@acme.co.ke")])
        # Finding I2: the next pass recognises its own attempt (no longer
        # "skipped_customer" for ever).
        for _ in range(2):
            self.clock += 1801
            self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})

    def test_if_it_had_not_landed_the_kept_password_goes_at_the_next_attempt(self):
        undo = self.failing(lands=False, unreadable=1)
        self.assertEqual(self.link(), "failed")
        undo()
        # The next read worked and showed no sender, so the shared one was given.
        self.assertEqual(self.sites.writes, [(SITE, SHARED)])
        self.assertEqual(self.link(), "backoff")
        self.assertEqual(len(self.stalwart.creds), 1)
        self.clock += 1801
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("h", "c2"): OURS})

    def test_kept_passwords_never_pile_up(self):
        self.sites.default[SITE] = dict(SHARED_NOW)
        for attempt in range(1, 5):
            first = self.read()
            undo = self.failing(lands=False, unreadable=5)
            self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "failed")
            undo()
            self.assertEqual(self.stalwart.creds, {("h", f"c{attempt}"): OURS})
            self.clock += 1801

    def test_a_landed_shared_write_is_recorded_and_releases_the_password(self):
        self.link()
        self.frappe.orders = []
        undo = self.failing("apply_shared")
        self.assertEqual(self.link(), "applied_shared")
        undo()
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.record(), {"emailId": SHARED})
        self.assertIn("reported failure", self.log_text())
        self.assertEqual(self.link(), "noop")

    def test_a_shared_write_that_cannot_be_checked_stays_a_failure(self):
        self.link()
        self.frappe.orders = []
        first = self.read()
        self.failing("apply_shared", unreadable=5)
        self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "failed")
        self.assertEqual(len(self.stalwart.creds), 1)
        self.assertEqual(self.record()["retryAfter"], self.clock + 1800)
        self.assertEqual(self.record()["emailId"], "accounts@acme.co.ke")

    def test_a_landed_fallback_is_not_reported_as_missing(self):
        for name in ("read failure", "domain write failure"):
            with self.subTest(failure=name):
                self.setUp()
                if name == "read failure":
                    self.frappe.unreadable.add(ACCOUNT)
                else:
                    self.sites.fail = True
                self.failing("apply_shared")
                self.assertEqual(self.link(), "failed")
                self.assertEqual(self.sites.default[SITE]["emailId"], SHARED)
                self.assertIn("now sends as the shared sender", self.log_text())
                self.assertNotIn("could not give it the shared sender", self.log_text())
                self.assertEqual("retryAfter" in self.record(), name != "read failure")

    def test_a_fallback_that_cannot_be_checked_is_logged(self):
        self.frappe.unreadable.add(ACCOUNT)
        first = self.read()
        status = self.sites.status
        reads = []

        def only_the_first(sites):
            reads.append(sites)
            if len(reads) == 1:
                return status(sites)
            return {s: {"site": s, "error": "OperationalError: gone"} for s in sites}

        def fails(site, **kw):
            raise ml.ApplyError(self.ERROR)

        self.sites.status = only_the_first
        self.sites.apply_shared = fails
        self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "failed")
        self.assertIn(f"could not give it the shared sender either ({self.ERROR})",
                      self.log_text())


class AttemptRulingTest(LinkCase):
    """Finding I2: a domain write is remembered as an attempt before it is made, so
    one that cannot be proven at the time is recognised once the site shows it."""

    ERROR = LandedWriteRulingTest.ERROR
    failing = LandedWriteRulingTest.failing
    read = LandedWriteRulingTest.read
    ATTEMPT = {"accountName": "Acme Traders", "emailId": "accounts@acme.co.ke",
               "accountId": "h", "credentialId": "c1"}
    ADOPTED = dict(ATTEMPT)

    def unproven(self):
        """A domain write over the shared sender that lands but cannot be checked."""
        self.sites.default[SITE] = dict(SHARED_NOW)
        first = self.read()
        undo = self.failing(unreadable=5)
        self.assertEqual(ml.link_site(self.ctx, SITE, ACCOUNT, first), "failed")
        undo()
        self.assertEqual(self.record()["attempt"], self.ATTEMPT)
        self.assertEqual(self.stalwart.creds, {("h", "c1"): OURS})

    def test_the_attempt_is_saved_before_the_write_and_holds_no_secret(self):
        seen = []

        def write(site, **kw):
            seen.append(self.record())
            FakeSites.apply_domain(self.sites, site, **kw)

        self.sites.apply_domain = write
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(seen[0]["attempt"], self.ATTEMPT)
        self.assertNotIn("attempt", self.record())  # a proven success removes it
        self.assertNotIn("app-secret", self.state_path.read_text())

    def test_an_unproven_write_is_adopted_and_falls_back_when_the_email_lapses(self):
        self.unproven()
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.record(), self.ADOPTED)
        self.assertIn("recorded as this script's", self.log_text())
        self.frappe.orders[0]["status"] = "Cancelled"
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.sites.retired, ["Murzak POS", "Acme Traders"])
        self.assertEqual(self.record(), {"emailId": SHARED})

    def test_a_lapse_found_with_the_attempt_falls_back_at_once(self):
        self.unproven()
        self.frappe.orders[0]["status"] = "Cancelled"
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})
        self.assertEqual(self.sites.default[SITE], SHARED_NOW)

    def test_a_stop_after_the_bench_committed_is_adopted(self):
        def stopped(site, **kw):
            FakeSites.apply_domain(self.sites, site, **kw)
            raise ml.Stopped(signal.SIGTERM)

        self.sites.default[SITE] = dict(SHARED_NOW)
        self.sites.apply_domain = stopped
        with self.assertRaises(ml.Stopped):
            self.link()
        del self.sites.apply_domain
        self.assertEqual(self.record()["attempt"], self.ATTEMPT)
        self.frappe.orders[0]["status"] = "Cancelled"
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})

    def test_a_write_that_commits_late_is_adopted_and_its_password_renewed(self):
        self.sites.default[SITE] = dict(SHARED_NOW)
        undo = self.failing(lands=False)
        self.assertEqual(self.link(), "failed")
        undo()
        self.assertEqual(self.stalwart.creds, {})  # proven unused, so deleted
        self.assertEqual(self.record()["attempt"], self.ATTEMPT)  # but not forgotten
        self.sites.default[SITE] = {"name": "Acme Traders", "emailId": "accounts@acme.co.ke"}
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("h", "c2"): OURS})
        self.assertEqual(self.link(), "noop")
        self.frappe.orders[0]["status"] = "Cancelled"
        self.assertEqual(self.link(), "applied_shared")
        self.assertEqual(self.stalwart.creds, {})

    def test_only_the_same_name_and_address_are_adopted(self):
        for current in ({"name": "Theirs", "emailId": "accounts@acme.co.ke"},
                        {"name": "Acme Traders", "emailId": "me@gmail.com"},
                        {"name": "ACME TRADERS", "emailId": "accounts@acme.co.ke"}):
            with self.subTest(current=current):
                self.setUp()
                self.unproven()
                self.sites.default[SITE] = dict(current)
                self.assertEqual(self.link(), "skipped_customer")
                self.assertEqual(self.record()["attempt"], self.ATTEMPT)
                self.assertNotIn("accountName", self.record())
                self.assertEqual(self.sites.default[SITE], current)

    def test_the_address_is_matched_without_case(self):
        self.unproven()
        self.sites.default[SITE] = {"name": "Acme Traders", "emailId": "Accounts@ACME.co.ke"}
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.record(), self.ADOPTED)

    def test_an_attempt_that_cannot_be_saved_changes_nothing(self):
        for current in (SHARED_NOW, None):
            with self.subTest(current=current):
                self.setUp()
                self.sites.default[SITE] = current
                with self.put_calls_fail(from_call=2):
                    self.assertEqual(self.link(), "failed")
                self.assertEqual(self.sites.writes, [])
                self.assertEqual(self.stalwart.creds, {})
                self.assertEqual(self.sites.default[SITE], current)
                self.assertNotIn("app-secret", self.log_text())

    def test_a_dropped_site_releases_the_attempts_password(self):
        self.unproven()
        self.sites.owners = []
        self.sites.gone = {SITE}
        self.assertEqual(ml.sweep(self.ctx), 0)
        self.assertEqual(self.stalwart.creds, {})
        self.assertIsNone(self.record())

    def test_a_newer_attempt_replaces_it_and_the_older_password_goes(self):
        self.unproven()
        self.sites.default[SITE] = dict(SHARED_NOW)  # it had not landed after all
        self.stalwart.mailboxes[("d-1", "accounts")] = {"id": "k", "aliases": []}
        self.clock += 1801
        self.assertEqual(self.link(), "applied_domain")
        self.assertEqual(self.stalwart.creds, {("k", "c2"): OURS})
        self.assertNotIn("attempt", self.record())
        self.assertNotIn("pendingRevoke", self.record())

    def test_a_quiet_pass_on_the_shared_sender_releases_it(self):
        self.unproven()
        self.sites.default[SITE] = dict(SHARED_NOW)  # it had not landed after all
        self.frappe.orders = []
        self.assertEqual(self.link(), "noop")
        self.assertEqual(self.stalwart.creds, {})
        self.assertNotIn("attempt", self.record())


class RunInGroupTest(unittest.TestCase):
    """The runner behind every murzak-shop-mail call."""

    def run_python(self, program, timeout=60, stdin=b""):
        return ml._run_in_group([sys.executable, "-c", program], env=dict(os.environ),
                                input=stdin, timeout=timeout)

    def test_input_output_and_exit_code_come_back(self):
        done = self.run_python(
            "import sys; sys.stdout.write(sys.stdin.read()); sys.exit(3)", stdin=b"hello")
        self.assertEqual((done.returncode, done.stdout), (3, b"hello"))

    def test_a_timeout_stops_the_process(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_python("import time; time.sleep(60)", timeout=1)
        self.assertLess(time.monotonic() - started, 30)

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX only")
    def test_a_timeout_stops_what_the_script_started_too(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = pathlib.Path(folder) / "saved"
            late = f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).touch()"
            program = ("import subprocess, sys, time; "
                       f"subprocess.Popen([sys.executable, '-c', {late!r}]); time.sleep(60)")
            with self.assertRaises(subprocess.TimeoutExpired):
                self.run_python(program, timeout=1)
            time.sleep(4)
            self.assertFalse(marker.exists())

    def signals_on_timeout(self, group_survives):
        """(signal, when) sent to the group of a process that times out."""
        sent, started = [], {}

        def killpg(group, signum):
            self.assertEqual(group, 4321)
            if signum:
                sent.append((signum, time.monotonic()))
            elif not group_survives:
                raise ProcessLookupError

        class Hung:
            pid = 4321

            def __init__(self, args, **kw):
                started.update(kw)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def communicate(self, input=None, timeout=None):
                raise subprocess.TimeoutExpired("shop-mail", timeout)

            def poll(self):
                return None

        with mock.patch.object(ml.subprocess, "Popen", Hung), \
                mock.patch.object(ml.os, "killpg", killpg, create=True), \
                mock.patch.object(ml.signal, "SIGKILL", 9, create=True), \
                mock.patch.object(ml, "KILL_GRACE", 0.4):
            with self.assertRaises(subprocess.TimeoutExpired):
                ml._run_in_group(["shop-mail"], env={}, input=b"", timeout=1)
        self.assertIs(started["start_new_session"], True)
        self.assertEqual([s for s, _ in sent], [signal.SIGTERM, 9])
        return sent[1][1] - sent[0][1]

    def test_the_group_is_asked_to_stop_and_killed_only_after_a_wait(self):
        self.assertGreaterEqual(self.signals_on_timeout(group_survives=True), 0.35)

    def test_a_group_that_stops_at_once_is_not_waited_for(self):
        self.assertLess(self.signals_on_timeout(group_survives=False), 0.3)

    def test_sites_use_it_unless_told_otherwise(self):
        sites = ml.Sites(pathlib.Path("."), SUFFIX, ["shop-mail"], log=print)
        seen = FakeRun()
        with mock.patch.object(ml, "_run_in_group", seen):
            ml.Sites(pathlib.Path("."), SUFFIX, ["shop-mail"], log=print).apply_shared(SITE)
        self.assertEqual(len(seen.calls), 1)
        self.assertIs(sites._run, ml._run_in_group)


class FrappeTest(unittest.TestCase):
    def frappe(self, status=200, body=None, error=None):
        self.sent = []

        def http(url, headers):
            self.sent.append((url, headers))
            if error:
                raise error
            return status, body

        return ml.Frappe("https://erp.example.test/", "KEY1", "SECRET2", http=http)

    def test_web_account(self):
        doc = {"name": "a/b c", "account_status": "Active"}
        self.assertEqual(self.frappe(body={"data": doc}).web_account("a/b c"), doc)
        self.assertEqual(self.sent, [(
            "https://erp.example.test/api/resource/Web%20Account/a%2Fb%20c",
            {"Authorization": "token KEY1:SECRET2"})])

    def test_mail_orders_query(self):
        rows = [mail_row()]
        self.assertEqual(self.frappe(body={"data": rows}).mail_orders(ACCOUNT), rows)
        ((url, _),) = self.sent
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(parts.path, "/api/resource/Checkout%20Order")
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.assertEqual(json.loads(query["filters"]),
                         [["web_account", "=", ACCOUNT], ["config_json", "like", '%"mailSetup"%']])
        self.assertEqual(json.loads(query["fields"]),
                         ["name", "web_account", "status", "creation", "config_json"])
        self.assertEqual(query["limit_page_length"], "0")

    def test_another_accounts_rows_are_dropped_even_if_the_filter_is_ignored(self):
        rows = [mail_row(name="THEIRS", web_account="WA-9"), mail_row(name="MINE")]
        got = self.frappe(body={"data": rows}).mail_orders(ACCOUNT)
        self.assertEqual([r["name"] for r in got], ["MINE"])

    def test_no_orders_is_an_empty_list(self):
        self.assertEqual(self.frappe(body={"data": []}).mail_orders(ACCOUNT), [])

    def test_unusable_replies_are_read_errors(self):
        replies = [(500, {}), (404, {"data": {}}), (200, None), (200, []), (200, {}),
                   (200, {"data": None}), (200, {"data": "x"}), (200, {"message": "no"})]
        for status, body in replies:
            for call in ("web_account", "mail_orders"):
                with self.subTest(status=status, body=body, call=call):
                    with self.assertRaises(ml.ReadError):
                        getattr(self.frappe(status, body), call)(ACCOUNT)

    def test_the_wrong_shape_of_data_is_a_read_error(self):
        with self.assertRaises(ml.ReadError):
            self.frappe(body={"data": []}).web_account(ACCOUNT)
        for data in ({}, ["CO-1"], [{"name": "CO-1"}]):
            with self.subTest(data=data), self.assertRaises(ml.ReadError):
                self.frappe(body={"data": data}).mail_orders(ACCOUNT)

    def test_transport_errors_carry_no_credentials(self):
        broken = self.frappe(error=ValueError("bad header token KEY1:SECRET2"))
        with self.assertRaises(ml.ReadError) as c:
            broken.web_account(ACCOUNT)
        self.assertEqual(str(c.exception), "Web Account: transport ValueError")
        self.assertNotIn("SECRET2", "".join(traceback.format_exception(c.exception)))

    def test_default_transport_sends_a_get_and_follows_no_redirect(self):
        seen = []

        def http_open(handler, request):
            seen.append(request)
            fields = email.message.Message()
            fields["Location"] = "http://elsewhere/"
            response = urllib.response.addinfourl(io.BytesIO(b""), fields, request.full_url, 302)
            response.msg = "Found"
            return response

        with mock.patch.object(urllib.request.HTTPHandler, "http_open", http_open):
            with self.assertRaises(ml.ReadError) as c:
                ml.Frappe("http://x", "k", "s").web_account(ACCOUNT)
        self.assertEqual(str(c.exception), "Web Account: http 302")
        (request,) = seen
        self.assertEqual((request.get_method(), request.data, request.timeout), ("GET", None, 30))
        self.assertEqual(request.get_header("Authorization"), "token k:s")


SUFFIX = "erp.murzaktech.tech"


def write_site(bench, name, config):
    folder = bench / "sites" / name
    folder.mkdir(parents=True, exist_ok=True)
    text = config if isinstance(config, str) else json.dumps(config)
    (folder / "site_config.json").write_text(text, encoding="utf-8")


def mark_bench(bench):
    (bench / "sites" / "common_site_config.json").write_text("{}", encoding="utf-8")


class FakeRun:
    """Stands in for subprocess.run."""

    def __init__(self, returncode=0, stdout=b"", stderr=b"", error=None):
        self.result = (returncode, stdout, stderr)
        self.error = error
        self.calls = []

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        if self.error:
            raise self.error
        code, out, err = self.result
        return subprocess.CompletedProcess(args, code, out, err)


class SitesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bench = pathlib.Path(folder.name)
        (self.bench / "sites").mkdir()
        self.logs = []

    def sites(self, run=None, **kw):
        kw.setdefault("mail_host", "mail.example.test")
        return ml.Sites(self.bench, SUFFIX, ["shop-mail"], log=self.logs.append,
                        run=run or FakeRun(), **kw)

    def apply(self, sites, **kw):
        kw = {"name": "Acme Traders", "address": "accounts@acme.co.ke",
              "login": "jane@acme.co.ke", "password": "pw-123-secret", **kw}
        sites.apply_domain(SITE, **kw)

    def test_tenant_sites_are_the_stamped_ones(self):
        mark_bench(self.bench)
        write_site(self.bench, OTHER, {"murzak_web_account": "WA-2"})
        write_site(self.bench, SITE, {"murzak_web_account": ACCOUNT, "db_password": "x"})
        write_site(self.bench, "internal.erp.murzaktech.tech", {"db_password": "x"})
        write_site(self.bench, "blank.erp.murzaktech.tech", {"murzak_web_account": ""})
        write_site(self.bench, "odd.erp.murzaktech.tech", {"murzak_web_account": 5})
        write_site(self.bench, "list.erp.murzaktech.tech", "[]")
        write_site(self.bench, "bad.erp.murzaktech.tech", "{not json")
        write_site(self.bench, "api.pos.murzaktech.tech", {"murzak_web_account": "WA-3"})
        write_site(self.bench, "Upper.erp.murzaktech.tech", {"murzak_web_account": "WA-4"})
        (self.bench / "sites" / "empty.erp.murzaktech.tech").mkdir()
        self.assertEqual(self.sites().tenant_sites(), [(SITE, ACCOUNT), (OTHER, "WA-2")])
        self.assertEqual(len(self.logs), 1)
        self.assertIn("bad.erp.murzaktech.tech", self.logs[0])

    def test_dropped_sites_are_tenant_names_without_a_folder(self):
        mark_bench(self.bench)
        write_site(self.bench, SITE, {"murzak_web_account": ACCOUNT})
        write_site(self.bench, "internal.erp.murzaktech.tech", {})  # exists, no owner stamp
        (self.bench / "sites" / "empty.erp.murzaktech.tech").mkdir()
        names = [SITE, OTHER, "internal.erp.murzaktech.tech", "empty.erp.murzaktech.tech",
                 "api.pos.murzaktech.tech", "../x.erp.murzaktech.tech", "Bad.erp.murzaktech.tech"]
        self.assertEqual(self.sites().dropped(names), [OTHER])

    def test_nothing_is_dropped_unless_the_folder_is_plainly_a_bench(self):
        self.assertEqual(self.sites().dropped([OTHER]), [])  # no common_site_config.json
        (self.bench / "sites").rmdir()
        self.assertEqual(self.sites().dropped([OTHER]), [])

    def test_nothing_is_dropped_when_the_folder_cannot_be_read(self):
        mark_bench(self.bench)
        sites = self.sites()
        with mock.patch.object(ml.os, "listdir", side_effect=PermissionError(13, "denied")):
            self.assertEqual(sites.dropped([OTHER]), [])

    def test_status_reads_every_site_in_one_run_whatever_the_exit_code(self):
        lines = [json.dumps({"site": SITE, "default": None}),
                 json.dumps({"site": OTHER, "error": "boom"}), "noise", "[1]",
                 json.dumps({"site": "stranger", "default": None}), '{"site": ["x"]}']
        run = FakeRun(1, "\n".join(lines).encode())
        got = self.sites(run).status([SITE, OTHER])
        self.assertEqual(got, {SITE: {"site": SITE, "default": None},
                               OTHER: {"site": OTHER, "error": "boom"}})
        ((args, kw),) = run.calls
        self.assertEqual(args, ["shop-mail", "--status", SITE, OTHER])
        self.assertGreater(kw["timeout"], 0)

    def test_a_site_missing_from_the_output_is_an_error(self):
        run = FakeRun(0, json.dumps({"site": SITE, "default": None}).encode())
        got = self.sites(run).status([SITE, OTHER])
        self.assertIn("error", got[OTHER])
        self.assertNotIn("error", got[SITE])

    def test_status_that_cannot_run_is_an_error_for_every_site(self):
        for error in (OSError("no such file"), subprocess.TimeoutExpired("shop-mail", 1)):
            with self.subTest(error=type(error).__name__):
                got = self.sites(FakeRun(error=error)).status([SITE, OTHER])
                self.assertEqual(sorted(got), [SITE, OTHER])
                self.assertTrue(all("error" in line for line in got.values()))

    def test_no_sites_runs_nothing(self):
        run = FakeRun()
        self.assertEqual(self.sites(run).status([]), {})
        self.assertEqual(run.calls, [])

    def test_the_password_travels_on_stdin_only(self):
        run = FakeRun()
        self.apply(self.sites(run), retire="Murzak POS")
        ((args, kw),) = run.calls
        self.assertEqual(args, ["shop-mail", "--sender", SITE])
        self.assertEqual(kw["input"], b"pw-123-secret\n")
        self.assertNotIn("pw-123-secret", " ".join([*args, *kw["env"].values()]))
        self.assertGreater(kw["timeout"], 0)
        sent = {k: v for k, v in kw["env"].items() if k.startswith("SENDER_")}
        self.assertEqual(sent, {
            "SENDER_NAME": "Acme Traders", "SENDER_ADDRESS": "accounts@acme.co.ke",
            "SENDER_LOGIN": "jane@acme.co.ke", "SENDER_SMTP_HOST": "mail.example.test",
            "SENDER_SMTP_PORT": "465", "SENDER_RETIRE_ACCOUNT": "Murzak POS"})

    def test_the_port_is_configurable_and_inherited_sender_settings_are_dropped(self):
        run = FakeRun()
        stray = {"SENDER_SMTP_SECURITY": "none", "SENDER_RETIRE_ACCOUNT": "Theirs"}
        with mock.patch.dict(os.environ, stray):
            self.apply(self.sites(run, smtp_port="587"))
            self.sites(run).apply_shared(SITE)
        first, second = (kw["env"] for _, kw in run.calls)
        self.assertEqual(first["SENDER_SMTP_PORT"], "587")
        self.assertNotIn("SENDER_SMTP_SECURITY", first)  # shop-mail derives it from the port
        self.assertNotIn("SENDER_RETIRE_ACCOUNT", first)
        self.assertEqual([k for k in second if k.startswith("SENDER_")], [])

    def test_apply_shared(self):
        run = FakeRun()
        self.sites(run).apply_shared(SITE, retire="Acme Traders")
        ((args, kw),) = run.calls
        self.assertEqual(args, ["shop-mail", SITE])
        self.assertEqual(kw["env"]["SENDER_RETIRE_ACCOUNT"], "Acme Traders")
        self.assertFalse(kw["input"])

    def test_failures_are_apply_errors_without_any_output(self):
        leak = b"traceback: login pw-123-secret refused"
        runs = [FakeRun(code, leak, leak) for code in (1, 2, 3, 137)]
        runs += [FakeRun(error=OSError("pw-123-secret")),
                 FakeRun(error=subprocess.TimeoutExpired("shop-mail", 1, output=leak, stderr=leak)),
                 FakeRun(error=ValueError("embedded null byte pw-123-secret"))]
        for run in runs:
            for call in (self.apply, lambda sites: sites.apply_shared(SITE)):
                with self.subTest(result=run.result[0], error=type(run.error).__name__):
                    with self.assertRaises(ml.ApplyError) as c:
                        call(self.sites(run))
                    printed = "".join(traceback.format_exception(c.exception))
                    self.assertNotIn("pw-123-secret", printed)
        self.assertNotIn("pw-123-secret", "\n".join(self.logs))

    def test_no_mail_host_means_no_domain_sender(self):
        run = FakeRun()
        with self.assertRaises(ml.ApplyError):
            self.apply(self.sites(run, mail_host=None))
        self.assertEqual(run.calls, [])


BASH = os.environ.get("BASH_BIN") or shutil.which("bash")
FAKE_BENCH_PYTHON = """#!/usr/bin/env bash
cat >/dev/null
env | grep -E '^(SHOP_|SENDER_|SMTP_PW=)' >> "$FAKE_LOG"
[ -z "$FAKE_OUT" ] || printf '%s\\n' "$FAKE_OUT"
"""


@unittest.skipUnless(BASH, "bash is needed to run murzak-shop-mail")
class ShopMailContractTest(unittest.TestCase):
    """Sites against the real murzak-shop-mail, with only the bench's Python faked."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = pathlib.Path(folder.name)
        self.bench = self.tmp / "bench"
        write_site(self.bench, SITE, {"murzak_web_account": ACCOUNT})
        python = self.bench / "env" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_bytes(FAKE_BENCH_PYTHON.encode())
        python.chmod(0o755)
        self.log = self.tmp / "fake.log"
        user = subprocess.run([BASH, "-c", "id -un"], capture_output=True, check=True)
        patched = mock.patch.dict(os.environ, {
            "HOME": self.tmp.as_posix(), "BENCH_DIR": self.bench.as_posix(),
            "BENCH_USER": user.stdout.decode().strip(), "FAKE_LOG": self.log.as_posix(),
            "FAKE_OUT": "", "MURZAK_SHOP_MAIL_ENV": (self.tmp / "none.env").as_posix()})
        patched.start()
        self.addCleanup(patched.stop)
        self.sites = ml.Sites(self.bench, SUFFIX, [BASH, (BIN / "murzak-shop-mail").as_posix()],
                              mail_host="mail.example.test", log=lambda line: None)

    def test_status(self):
        os.environ["FAKE_OUT"] = json.dumps({"site": SITE, "default": None})
        self.assertEqual(self.sites.status([SITE]), {SITE: {"site": SITE, "default": None}})

    def test_domain_sender(self):
        self.sites.apply_domain(SITE, name="Acme Traders", address="accounts@acme.co.ke",
                                login="jane@acme.co.ke", password="pw-123-secret",
                                retire="Murzak POS")
        got = dict(line.split("=", 1) for line in self.log.read_text().splitlines() if "=" in line)
        self.assertEqual(got["SMTP_PW"], "pw-123-secret")
        self.assertEqual(
            (got["SHOP_SITE"], got["SHOP_MAIL_NAME"], got["SHOP_MAIL_FROM"], got["SHOP_SMTP_USER"]),
            (SITE, "Acme Traders", "accounts@acme.co.ke", "jane@acme.co.ke"))
        self.assertEqual((got["SHOP_SMTP_HOST"], got["SHOP_SMTP_PORT"], got["SHOP_SMTP_SECURITY"]),
                         ("mail.example.test", "465", "ssl"))
        self.assertEqual(got["SHOP_RETIRE_ACCOUNT"], "Murzak POS")

    def test_unconfigured_shared_sender_is_an_apply_error(self):
        with self.assertRaises(ml.ApplyError) as c:
            self.sites.apply_shared(SITE)
        self.assertIn("exited 3", str(c.exception))


STALWART_ENV = """# admin access
STALWART_URL=http://127.0.0.1:8080/
STALWART_API_KEY="key #1 secret"
MAIL_HOST=mail.example.test
"""
FRAPPE_ENV = """FRAPPE_BASE_URL=https://erp.example.test/
export FRAPPE_API_KEY='KEY1'
FRAPPE_API_SECRET=SECRET2
"""
SHOP_ENV = """SHOP_SMTP_HOST=smtp.example.test
SHOP_SMTP_PASSWORD=$'od\\'d
SHOP_MAIL_FROM=no-reply@murzaktech.tech   # must be a verified sender
SHOP_MAIL_NAME=Murzak\\ POS
"""


class MainCase(unittest.TestCase):
    """A bench and its config files, with the network and murzak-shop-mail faked."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = pathlib.Path(folder.name)
        self.bench = self.tmp / "bench"
        write_site(self.bench, SITE, {"murzak_web_account": ACCOUNT})
        write_site(self.bench, "internal.erp.murzaktech.tech", {})
        mark_bench(self.bench)
        self.state_path = self.tmp / "state" / "mail-link.json"
        self.env_file("frappe.env", FRAPPE_ENV)
        self.env_file("stalwart.env", STALWART_ENV)
        self.env_file("shop.env", SHOP_ENV)
        patched = mock.patch.dict(os.environ, {
            "BENCH_DIR": str(self.bench), "BENCH_SITE_SUFFIX": SUFFIX,
            "MURZAK_FRAPPE_ENV": str(self.tmp / "frappe.env"),
            "MURZAK_STALWART_ENV": str(self.tmp / "stalwart.env"),
            "MURZAK_SHOP_MAIL_ENV": str(self.tmp / "shop.env"),
            "MURZAK_MAIL_LINK_STATE": str(self.state_path),
            "MURZAK_SHOP_MAIL_BIN": "shop-mail-bin"})
        patched.start()
        self.addCleanup(patched.stop)
        self.http_calls = []
        self.run_fake = FakeRun(0, json.dumps({"site": SITE, "default": None}).encode())
        self.err = io.StringIO()
        # The tests own their config files; on the server they run without sudo.
        owner = os.getuid() if hasattr(os, "getuid") else 0
        for target, name, value in ((ml, "_urllib_http", self.http),
                                    (ml, "_run_in_group", self.run_fake),
                                    (ml, "SECRET_FILE_OWNER", owner),
                                    (sys, "stderr", self.err)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def env_file(self, name, text):
        path = self.tmp / name
        if path.exists():
            path.chmod(0o600)
        path.write_bytes(text.encode())
        path.chmod(0o600)

    def http(self, url, headers, body=None, timeout=None):
        self.http_calls.append((url, headers, body))
        if body is not None:
            return 200, reply(body["methodCalls"][0][0], {"list": []})
        return 200, {"data": [] if "Checkout" in url else {"name": ACCOUNT}}

    def context(self):
        seen = []
        with mock.patch.object(ml, "sweep", lambda ctx: seen.append(ctx) or 0):
            self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())
        return seen[0]

    def refused(self, argv=("sweep",)):
        self.assertEqual(ml.main(list(argv)), 2, self.err.getvalue())
        self.assertEqual((self.http_calls, self.run_fake.calls), ([], []))


class MainTest(MainCase):
    def test_bad_arguments(self):
        for argv in ([], ["go"], ["site"], ["sweep", "x"], ["site", SITE, OTHER]):
            with self.subTest(argv=argv):
                self.refused(argv)

    def test_bad_site_names(self):
        for name in ("Bad_Site", "../x." + SUFFIX, "ghost." + SUFFIX, "api.pos.murzaktech.tech",
                     SITE + "\n", "--help"):
            with self.subTest(name=name):
                self.refused(["site", name])

    def test_a_missing_bench_is_refused(self):
        os.environ["BENCH_DIR"] = str(self.tmp / "nowhere")
        self.refused()

    def test_a_site_without_the_owner_stamp_is_not_touched(self):
        self.assertEqual(ml.main(["site", "internal.erp.murzaktech.tech"]), 0)
        self.assertEqual((self.http_calls, self.run_fake.calls), ([], []))

    def test_a_site_whose_config_cannot_be_read_is_a_failure(self):
        write_site(self.bench, SITE, "{not json")
        self.assertEqual(ml.main(["site", SITE]), 1)
        self.assertEqual(self.run_fake.calls, [])

    def test_site_links_one_site_end_to_end(self):
        self.assertEqual(ml.main(["site", SITE]), 0, self.err.getvalue())
        read = ["shop-mail-bin", "--status", SITE]
        self.assertEqual([args for args, _ in self.run_fake.calls],
                         [read, read, ["shop-mail-bin", SITE]])
        self.assertEqual(json.loads(self.state_path.read_text()), {SITE: {"emailId": SHARED}})
        self.assertIn("applied_shared", self.err.getvalue())
        self.assertNotIn("SECRET2", self.err.getvalue())

    def test_site_exits_1_only_when_it_failed(self):
        self.run_fake.result = (1, b"", b"")
        self.assertEqual(ml.main(["site", SITE]), 1)

    def test_sweep_end_to_end(self):
        self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())
        self.assertEqual(len(self.run_fake.calls), 3)  # read, read again, write

    def test_sweep_forgets_a_site_removed_from_the_bench(self):
        ml.State(self.state_path, print).put(OTHER, {"emailId": SHARED})
        self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())
        self.assertEqual(list(json.loads(self.state_path.read_text())), [SITE])

    def test_configuration_is_read(self):
        ctx = self.context()
        self.assertEqual(ctx.shared_from, SHARED)
        ctx.frappe.web_account(ACCOUNT)
        ctx.stalwart.domain("acme.co.ke")
        (frappe_call, stalwart_call) = self.http_calls
        self.assertEqual(frappe_call[0], "https://erp.example.test/api/resource/Web%20Account/WA-1")
        self.assertEqual(frappe_call[1], {"Authorization": "token KEY1:SECRET2"})
        self.assertEqual(stalwart_call[0], "http://127.0.0.1:8080/jmap")
        self.assertEqual(stalwart_call[1], {"Authorization": "Bearer key #1 secret"})
        ctx.sites.apply_domain(SITE, name="n", address="a@b", login="a@b", password="p")
        env = self.run_fake.calls[-1][1]["env"]
        self.assertEqual((env["SENDER_SMTP_HOST"], env["SENDER_SMTP_PORT"]),
                         ("mail.example.test", "465"))
        self.assertNotIn("key #1 secret", env.values())
        self.assertNotIn("SECRET2", env.values())

    def test_basic_auth_and_port(self):
        self.env_file("stalwart.env", STALWART_ENV
                      + "STALWART_AUTH=basic\nSTALWART_API_USER=admin\nMAIL_SMTP_PORT=587\n")
        ctx = self.context()
        ctx.stalwart.domain("a.ke")
        expected = base64.b64encode(b"admin:key #1 secret").decode()
        self.assertEqual(self.http_calls[0][1], {"Authorization": f"Basic {expected}"})
        ctx.sites.apply_domain(SITE, name="n", address="a@b", login="a@b", password="p")
        self.assertEqual(self.run_fake.calls[-1][1]["env"]["SENDER_SMTP_PORT"], "587")

    def test_optional_files_may_be_absent(self):
        (self.tmp / "stalwart.env").unlink()
        (self.tmp / "shop.env").unlink()
        ctx = self.context()
        self.assertIsNone(ctx.stalwart)
        self.assertIsNone(ctx.shared_from)

    def test_incomplete_configuration_is_refused_without_echoing_it(self):
        cases = {
            "stalwart.env": ["STALWART_URL=http://x\nSTALWART_API_KEY=k3y\n",
                             STALWART_ENV + "STALWART_AUTH=digest\n",
                             STALWART_ENV + "STALWART_AUTH=basic\n",
                             STALWART_ENV + "MAIL_SMTP_PORT=smtp\n",
                             STALWART_ENV.replace("http://", "ftp://")],
            "frappe.env": ["FRAPPE_BASE_URL=https://x\nFRAPPE_API_KEY=k3y\n",
                           FRAPPE_ENV + 'FRAPPE_API_SECRET="k3y\n',
                           FRAPPE_ENV.replace("https://", "")],
            "shop.env": ['SHOP_MAIL_FROM="k3y\n'],
        }
        for name, texts in cases.items():
            good = (self.tmp / name).read_text()
            for text in texts:
                with self.subTest(name=name, text=text):
                    self.env_file(name, text)
                    self.refused()
            self.env_file(name, good)
        self.assertNotIn("k3y", self.err.getvalue())

    def test_missing_frappe_settings_are_refused(self):
        (self.tmp / "frappe.env").unlink()
        self.refused()

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX only")
    def test_a_readable_stalwart_file_is_refused(self):
        for mode in (0o640, 0o604, 0o700):
            with self.subTest(mode=oct(mode)):
                (self.tmp / "stalwart.env").chmod(mode)
                self.refused()
        (self.tmp / "stalwart.env").chmod(0o400)
        self.assertIsNotNone(self.context().stalwart)

    def test_a_stalwart_file_not_owned_by_root_is_refused(self):
        """Finding M3. Faked so that it also runs where files have no owners."""
        path = str(self.tmp / "stalwart.env")
        real = os.stat

        def fake_stat(target, *args, **kwargs):
            found = real(target, *args, **kwargs)
            if str(target) != path:
                return found
            return mock.Mock(st_mode=stat.S_IFREG | 0o600, st_uid=self.uid)

        with mock.patch.object(ml.os, "stat", fake_stat), \
                mock.patch.object(ml.os, "getuid", create=True, return_value=0), \
                mock.patch.object(ml, "SECRET_FILE_OWNER", 0):
            self.uid = 1000
            self.refused()
            self.assertIn("owned by root", self.err.getvalue())
            self.uid = 0
            self.assertIsNotNone(self.context().stalwart)

    def fake_fcntl(self, held):
        calls = []

        def flock(handle, flags):
            calls.append((handle.name, flags))
            if held:
                raise BlockingIOError(11, "Resource temporarily unavailable")

        return calls, mock.patch.object(
            ml, "fcntl", mock.Mock(flock=flock, LOCK_EX=2, LOCK_NB=4))

    def test_a_held_lock_means_leave_it_to_the_other_run(self):
        for argv in (["sweep"], ["site", SITE]):
            with self.subTest(argv=argv):
                calls, patched = self.fake_fcntl(held=True)
                with patched:
                    self.assertEqual(ml.main(argv), 0)
                self.assertEqual(calls, [(str(self.state_path) + ".lock", 6)])
                self.assertEqual((self.http_calls, self.run_fake.calls), ([], []))
        self.assertIn("lock", self.err.getvalue())

    def test_a_free_lock_is_taken(self):
        calls, patched = self.fake_fcntl(held=False)
        with patched:
            self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.run_fake.calls), 3)

    def test_no_fcntl_means_no_lock(self):
        with mock.patch.object(ml, "fcntl", None):
            self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())

    def test_an_unusable_state_folder_is_a_failure_not_a_crash(self):
        (self.tmp / "state").write_text("a file where the folder should be")
        _, patched = self.fake_fcntl(held=False)
        with patched:
            self.assertEqual(ml.main(["sweep"]), 1)
        self.assertEqual(self.run_fake.calls, [])


REAL_RUN_IN_GROUP = ml._run_in_group
STOP_SIGNALS = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]


class StopSignalTest(MainCase):
    """Ruling (i): SIGTERM or SIGHUP (what `timeout` sends) stops the script being
    waited for and ends the run. A sweep of two sites, each needing the shared
    sender, with only subprocess.Popen faked."""

    def setUp(self):
        super().setUp()
        write_site(self.bench, OTHER, {"murzak_web_account": ACCOUNT})
        # Stands in for the default action, so that a signal nothing handles fails
        # the test instead of ending the test run.
        self.unhandled = []
        self.sentinel = lambda signum, frame: self.unhandled.append(signum)
        for signum in STOP_SIGNALS:
            self.addCleanup(signal.signal, signum, signal.signal(signum, self.sentinel))
        self.started, self.waited, self.stopped = [], [], []
        self.at_start = self.at_wait = self.at_stop = lambda args: None
        for target, name, value in ((ml, "_run_in_group", REAL_RUN_IN_GROUP),
                                    (ml.subprocess, "Popen", self.popen),
                                    (ml, "_stop", self.stop)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def popen(self, args, **kw):
        case, args = self, list(args[1:])

        class Process:
            pid = 4321
            returncode = 0

            def communicate(self, input=None, timeout=None):
                case.waited.append(args)
                case.at_wait(args)
                if args[0] != "--status":
                    return b"", b""
                lines = [json.dumps({"site": s, "default": None}) for s in args[1:]]
                return "\n".join(lines).encode(), b""

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        self.started.append(args)
        self.at_start(args)
        process = Process()
        process.args = args
        return process

    def stop(self, process):
        self.at_stop(process.args)
        self.stopped.append(process.args)  # reached only if the stop was not cut short

    FIRST_WRITE = [SITE]
    UP_TO_FIRST_WRITE = [["--status", SITE, OTHER], ["--status", SITE], [SITE]]

    def on_first_write(self, action):
        return lambda args: action() if args == self.FIRST_WRITE else None

    def assert_stopped_run(self, signum):
        self.assertEqual(ml.main(["sweep"]), 128 + signum, self.err.getvalue())
        # Nothing was started for the second site, and nothing went unhandled.
        self.assertEqual(self.started, self.UP_TO_FIRST_WRITE)
        self.assertEqual(self.stopped, [self.FIRST_WRITE])
        self.assertEqual(self.unhandled, [])
        self.assertIn(f"stopped by {signal.Signals(signum).name}", self.err.getvalue())

    def test_a_signal_stops_the_script_being_waited_for_and_ends_the_run(self):
        for signum in STOP_SIGNALS:
            with self.subTest(signal=signum):
                self.started.clear()
                self.stopped.clear()
                self.at_wait = self.on_first_write(lambda: signal.raise_signal(signum))
                self.assert_stopped_run(signum)

    def test_further_signals_do_not_cut_the_stop_short(self):
        self.at_wait = self.on_first_write(lambda: signal.raise_signal(signal.SIGTERM))
        self.at_stop = lambda args: [signal.raise_signal(s) for s in STOP_SIGNALS]
        self.assert_stopped_run(signal.SIGTERM)

    def test_a_signal_during_a_stop_already_under_way_waits_for_it(self):
        def time_out():
            raise subprocess.TimeoutExpired("shop-mail", 120)

        self.at_wait = self.on_first_write(time_out)
        self.at_stop = lambda args: signal.raise_signal(signal.SIGTERM)
        self.assert_stopped_run(signal.SIGTERM)

    def test_a_signal_while_the_script_starts_still_stops_it(self):
        self.at_start = self.on_first_write(lambda: signal.raise_signal(signal.SIGTERM))
        self.assert_stopped_run(signal.SIGTERM)
        self.assertNotIn(self.FIRST_WRITE, self.waited)

    def test_a_signal_while_a_write_is_recorded_waits_for_the_record(self):
        real = ml.State.put

        def put(state, site, record):
            if "emailId" in record:
                signal.raise_signal(signal.SIGTERM)
            real(state, site, record)

        with mock.patch.object(ml.State, "put", put):
            self.assertEqual(ml.main(["sweep"]), 128 + signal.SIGTERM, self.err.getvalue())
        self.assertEqual(json.loads(self.state_path.read_text()), {SITE: {"emailId": SHARED}})
        self.assertEqual((self.started, self.stopped), (self.UP_TO_FIRST_WRITE, []))

    def test_the_previous_handlers_are_put_back(self):
        self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())
        for signum in STOP_SIGNALS:
            self.assertIs(signal.getsignal(signum), self.sentinel)

    def test_the_next_run_starts_unstopped(self):
        self.at_wait = self.on_first_write(lambda: signal.raise_signal(signal.SIGTERM))
        self.assert_stopped_run(signal.SIGTERM)
        self.at_wait = lambda args: None
        self.assertEqual(ml.main(["sweep"]), 0, self.err.getvalue())


@unittest.skipUnless(os.name == "posix", "signals and process groups are POSIX only")
class RealStopSignalTest(MainCase):
    """The script as the runner starts it, signalled while murzak-shop-mail runs."""

    def run_and_stop(self, prefix, send, expected):
        # A separate process cannot be told whom to expect as the owner of the
        # mail server file (it must be root), so it runs without one: the site,
        # which has no sender, then needs only murzak-shop-mail.
        (self.tmp / "stalwart.env").unlink(missing_ok=True)
        started, marker = self.tmp / "started", self.tmp / "saved"
        shop_mail = self.tmp / "slow-shop-mail"
        shop_mail.write_bytes(
            f"#!/bin/sh\n(sleep 5; touch '{marker}') &\ntouch '{started}'\nsleep 60\n".encode())
        shop_mail.chmod(0o755)
        env = {**os.environ, "MURZAK_SHOP_MAIL_BIN": str(shop_mail)}
        command = [*prefix, sys.executable, "-B", str(BIN / "murzak-mail-link"), "site", SITE]
        with subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as process:
            try:
                deadline = time.monotonic() + 20
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(started.exists(), "murzak-shop-mail never started")
                if send:
                    process.send_signal(send)
                self.assertEqual(process.wait(timeout=30), expected)
            finally:
                if process.poll() is None:
                    process.kill()
        time.sleep(6)
        self.assertFalse(marker.exists(), "what murzak-shop-mail started was left running")
        started.unlink()

    def test_a_signal_leaves_nothing_running(self):
        for signum in STOP_SIGNALS:
            with self.subTest(signal=signum):
                self.run_and_stop([], signum, 128 + signum)

    @unittest.skipUnless(shutil.which("timeout"), "coreutils timeout is needed")
    def test_timeout_leaves_nothing_running(self):
        self.run_and_stop(["timeout", "-k", "30", "3"], None, 124)


FRAPPE_STATUS_STUB = """import json, pathlib, types
local = types.SimpleNamespace(conf={})
_site = []

def init(site, sites_path="."):
    _site[:] = [site]

def connect():
    pass

def destroy():
    pass

def _default(*args, **kwargs):
    path = pathlib.Path(_site[0]) / "default.json"
    return json.loads(path.read_text()) if path.exists() else None

db = types.SimpleNamespace(get_value=_default)
"""


class WiringTest(unittest.TestCase):
    """The bench runner and the provisioner call the script and survive it."""

    RUNNER = ("# ---- 0d.", "# ---- 1. fetch")
    PROVISION = ("# ---- 6d.", "# ---- 7. result")

    def test_wiring_is_non_fatal(self):
        runner = (BIN / "murzak-bench-runner").read_text(encoding="utf-8")
        self.assertIn("/usr/local/bin/murzak-mail-link sweep || log", runner)
        prov = (BIN / "murzak-bench-provision").read_text(encoding="utf-8")
        self.assertIn('/usr/local/bin/murzak-mail-link site "$SITE" >&2 || mail_rc=$?', prov)

    def test_both_calls_have_a_time_limit(self):
        runner = (BIN / "murzak-bench-runner").read_text(encoding="utf-8")
        self.assertIn("timeout -k 30 600 /usr/local/bin/murzak-mail-link sweep || log", runner)
        prov = (BIN / "murzak-bench-provision").read_text(encoding="utf-8")
        self.assertIn(
            'timeout -k 30 300 /usr/local/bin/murzak-mail-link site "$SITE" >&2 || mail_rc=$?',
            prov)

    def run_block(self, script, markers, commands, variables=""):
        """Run one step of a host script in strict mode. `commands` maps each command
        that is installed to its exit code, or to the body of its sh script."""
        text = (BIN / script).read_text(encoding="utf-8")
        begin, end = (text.index(marker) for marker in markers)
        with tempfile.TemporaryDirectory() as folder:
            stubs = pathlib.Path(folder)
            for name, body in commands.items():
                if isinstance(body, int):
                    body = f'echo "ran {name} $*"\nexit {body}\n'
                stub = stubs / name
                stub.write_bytes(f"#!/bin/sh\n{body}".encode())
                stub.chmod(0o755)
            block = text[begin:end].replace("/usr/local/bin/", stubs.as_posix() + "/")
            # timeout is replaced by a function that reports the limit it was given.
            harness = ("set -euo pipefail\n"
                       "log() { printf 'log: %s\\n' \"$*\" >&2; }\n"
                       "timeout() { echo \"limit $1 $2 $3\" >&2; shift 3; \"$@\"; }\n"
                       f"{variables}\n{block}\necho reached-the-end\n")
            done = subprocess.run([BASH], input=harness.encode(), capture_output=True, timeout=60)
        out, err = done.stdout.decode(), done.stderr.decode()
        self.assertEqual(done.returncode, 0, err)
        self.assertEqual(out.splitlines()[-1], "reached-the-end", err)
        return out, err

    def run_runner(self, commands, rest):
        """The runner's step 0d in strict mode, then `rest` standing in for the
        remainder of a run. Returns (exit code, stdout, stderr)."""
        text = (BIN / "murzak-bench-runner").read_text(encoding="utf-8")
        begin, end = (text.index(marker) for marker in self.RUNNER)
        with tempfile.TemporaryDirectory() as folder:
            stubs = pathlib.Path(folder)
            for name, code in commands.items():
                stub = stubs / name
                stub.write_bytes(f'#!/bin/sh\necho "ran {name} $*"\nexit {code}\n'.encode())
                stub.chmod(0o755)
            block = text[begin:end].replace("/usr/local/bin/", stubs.as_posix() + "/")
            harness = ("set -euo pipefail\n"
                       "log() { printf 'log: %s\\n' \"$*\" >&2; }\n"
                       "die() { log \"FATAL: $*\"; exit 1; }\n"
                       "timeout() { echo \"limit $1 $2 $3\" >&2; shift 3; \"$@\"; }\n"
                       f"{block}\n{rest}\n")
            done = subprocess.run([BASH], input=harness.encode(), capture_output=True, timeout=60)
        return done.returncode, done.stdout.decode(), done.stderr.decode()

    # Every way a run can end after step 0d: (the rest of the run, its exit code).
    RUN_ENDINGS = {
        "builds done": ('echo builds-done\nlog "run complete"', 0),
        "no jobs": ('echo builds-done\n[ 0 -gt 0 ] || exit 0', 0),
        "job query failed": ('echo builds-done\ndie "job query failed"', 1),
        "a fetch that fails under set -e": ('echo builds-done\njobs_json="$(false)"', 1),
        "a failure in the build loop": (
            'echo builds-done\necho job | while IFS= read -r j; do false; done\necho not-reached', 1),
        "subshells on the way": (
            'x="$(echo hi)"\necho job | while IFS= read -r j; do :; done\necho builds-done', 0),
    }

    @unittest.skipUnless(BASH, "bash is needed")
    def test_the_runner_step_runs_once_after_the_builds_on_every_ending(self):
        """Finding I5: the mail sweep never delays a build, and still runs every pass."""
        for ending, (rest, code) in self.RUN_ENDINGS.items():
            for link in (0, 1, 2, 124, 137, 143):
                with self.subTest(ending=ending, link=link):
                    rc, out, err = self.run_runner({"murzak-mail-link": link}, rest)
                    self.assertEqual(rc, code, err)  # the runner's own exit status
                    self.assertEqual(out.splitlines(), ["builds-done", "ran murzak-mail-link sweep"])
                    self.assertEqual(err.count("limit -k 30 600"), 1)
                    self.assertEqual("builds are unaffected" in err, link != 0)
                    self.assertNotIn("not-reached", out)

    @unittest.skipUnless(BASH, "bash is needed")
    def test_the_runner_step_without_mail_link(self):
        for ending, (rest, code) in self.RUN_ENDINGS.items():
            with self.subTest(ending=ending):
                rc, out, err = self.run_runner({}, rest)
                self.assertEqual((rc, out.splitlines()), (code, ["builds-done"]))
                self.assertNotIn("limit", err)
                self.assertNotIn("mail-link", err)

    def test_the_runner_fetches_jobs_after_setting_up_the_step(self):
        runner = (BIN / "murzak-bench-runner").read_text(encoding="utf-8")
        step = runner.index(self.RUNNER[0])
        self.assertLess(step, runner.index(self.RUNNER[1]))
        # The sweep is called only from the exit handler, never inline before builds.
        self.assertEqual(runner.count("/usr/local/bin/murzak-mail-link sweep"), 1)
        self.assertIn("trap ", runner[step:runner.index(self.RUNNER[1])])

    def provision(self, exits, pos_host=""):
        out, err = self.run_block(
            "murzak-bench-provision", self.PROVISION, exits,
            f"SITE={SITE}\nPOS_HOST={pos_host}")
        # Only the JSON result may reach the provisioner's stdout.
        self.assertEqual(out.splitlines(), ["reached-the-end"])
        return err

    @unittest.skipUnless(BASH, "bash is needed")
    def test_the_provisioner_calls_mail_link_for_every_site(self):
        for pos_host in ("", "acme.pos.murzaktech.tech"):
            with self.subTest(pos=bool(pos_host)):
                err = self.provision({"murzak-mail-link": 0, "murzak-shop-mail": 0}, pos_host)
                self.assertEqual(err.splitlines(),
                                 ["limit -k 30 300", f"ran murzak-mail-link site {SITE}"])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_a_mail_link_failure_is_a_warning_naming_the_command(self):
        for code in (1, 2, 124, 137, 143):
            with self.subTest(exit=code):
                err = self.provision({"murzak-mail-link": code})
                self.assertIn("log: WARNING", err)
                self.assertIn(f"(murzak-mail-link site {SITE} exit {code})", err)
                self.assertIn(f"run: murzak-mail-link site {SITE}", err)

    # Rulings (k) and (l): a POS shop that mail-link did not deal with, because it
    # failed or is not installed, gets the shared sender only when murzak-shop-mail
    # says it has no sender at all.

    POS = "acme.pos.murzaktech.tech"
    NO_SENDER = json.dumps({"site": SITE, "default": None})
    OWN_SENDER = json.dumps(
        {"site": SITE, "default": {"name": "My Gmail", "emailId": "me@gmail.com"}})
    SHARED_SENDER = json.dumps(
        {"site": SITE, "default": {"name": "Murzak POS", "emailId": SHARED}})
    BRANCHES = (1, None)  # mail-link fails; mail-link is not installed
    LINK_FAILED = ["limit -k 30 300", f"ran murzak-mail-link site {SITE}"]
    STATUS_READ = ["limit -k 30 120", f"ran murzak-shop-mail --status {SITE}"]
    SHARED_WRITE = ["limit -k 30 120", f"ran murzak-shop-mail {SITE}"]

    @staticmethod
    def shop_mail(status="", status_exit=0, write_exit=0):
        """A murzak-shop-mail whose --status prints `status`."""
        return ('if [ "$1" = --status ]; then\n'
                '  echo "ran murzak-shop-mail $*" >&2\n'
                f"  printf '%s\\n' '{status}'\n"
                f"  exit {status_exit}\n"
                "fi\n"
                'echo "ran murzak-shop-mail $*"\n'
                f"exit {write_exit}\n")

    def shop_step(self, shop_mail, link=1, pos_host=POS):
        """Step 6d for a site mail-link did not deal with: (the calls and the log
        lines that follow mail-link's). `link` is its exit code, or None if it is not
        installed. After a failure its warning must come first."""
        commands = {}
        if link is not None:
            commands["murzak-mail-link"] = link
        if shop_mail is not None:
            commands["murzak-shop-mail"] = shop_mail
        lines = self.provision(commands, pos_host).splitlines()
        calls = [line for line in lines if line.startswith(("limit ", "ran "))]
        logs = [line for line in lines if line.startswith("log: ")]
        if link is None:
            self.assertNotIn("murzak-mail-link", "\n".join(lines))
            return calls, logs
        self.assertEqual(calls[:2], self.LINK_FAILED)
        self.assertTrue(logs[0].startswith("log: WARNING"), logs)
        self.assertIn(f"(murzak-mail-link site {SITE} exit {link})", logs[0])
        self.assertIn(f"run: murzak-mail-link site {SITE}", logs[0])
        return calls[2:], logs[1:]

    @unittest.skipUnless(BASH, "bash is needed")
    def test_a_shop_with_no_sender_gets_the_shared_one(self):
        for link in (1, 2, 124, 137, 143, None):
            with self.subTest(link=link):
                calls, logs = self.shop_step(self.shop_mail(self.NO_SENDER), link)
                self.assertEqual(calls, self.STATUS_READ + self.SHARED_WRITE)
                self.assertEqual(len(logs), 1, logs)
                self.assertTrue(logs[0].startswith("log: NOTE"), logs)
                self.assertIn("had no sender; murzak-shop-mail gave it the shared one", logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_a_shop_with_any_sender_is_left_alone(self):
        for link in self.BRANCHES:
            for status in (self.OWN_SENDER, self.SHARED_SENDER):
                with self.subTest(link=link, status=status):
                    calls, logs = self.shop_step(self.shop_mail(status), link)
                    self.assertEqual(calls, self.STATUS_READ)
                    self.assertEqual(len(logs), 1, logs)
                    self.assertTrue(logs[0].startswith("log: NOTE"), logs)
                    self.assertIn("already has a sender; left as it is", logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_a_shop_whose_sender_cannot_be_read_is_left_alone(self):
        error = json.dumps({"site": SITE, "error": "the bench did not report on this site"})
        other = json.dumps({"site": OTHER, "default": None})
        cases = {
            "error line": (error, 1),
            "no output": ("", 0),
            "no output, failed": ("", 1),
            "timed out": ("", 124),
            "refused": ("", 2),
            "empty default but failed": (self.NO_SENDER, 1),
            "another site": (other, 0),
            "not a report": ("default: null", 0),
        }
        for link in self.BRANCHES:
            for name, (status, status_exit) in cases.items():
                with self.subTest(link=link, case=name):
                    calls, logs = self.shop_step(self.shop_mail(status, status_exit), link)
                    self.assertEqual(calls, self.STATUS_READ)
                    self.assertEqual(len(logs), 1, logs)
                    self.assertTrue(logs[0].startswith("log: WARNING"), logs)
                    self.assertIn("could not read the sender", logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_a_missing_shop_mail_does_not_stop_the_build(self):
        for link in self.BRANCHES:
            with self.subTest(link=link):
                calls, logs = self.shop_step(None, link)
                self.assertEqual(calls, ["limit -k 30 120"])
                self.assertEqual(len(logs), 1, logs)
                self.assertIn("could not read the sender", logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_a_failed_shared_write_is_reported(self):
        for link in self.BRANCHES:
            for code in (1, 124, 137):
                with self.subTest(link=link, exit=code):
                    calls, logs = self.shop_step(
                        self.shop_mail(self.NO_SENDER, write_exit=code), link)
                    self.assertEqual(calls, self.STATUS_READ + self.SHARED_WRITE)
                    self.assertEqual(len(logs), 1, logs)
                    self.assertTrue(logs[0].startswith("log: WARNING"), logs)
                    self.assertIn(f"(murzak-shop-mail {SITE} exit {code})", logs[0])
                    self.assertIn(f"run: murzak-shop-mail {SITE}", logs[0])
                    # Finding M5: that command replaces any sender, so check first.
                    self.assertIn(f"check first with: murzak-shop-mail --status {SITE}", logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_an_unconfigured_shared_sender_is_a_note(self):
        for link in self.BRANCHES:
            with self.subTest(link=link):
                calls, logs = self.shop_step(
                    self.shop_mail(self.NO_SENDER, write_exit=3), link)
                self.assertEqual(calls, self.STATUS_READ + self.SHARED_WRITE)
                self.assertEqual(len(logs), 1, logs)
                self.assertTrue(logs[0].startswith("log: NOTE"), logs)
                self.assertIn(f"not configured on this host (murzak-shop-mail {SITE} exit 3)",
                              logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_the_step_understands_the_real_status_report(self):
        """The fallback acts on what the real murzak-shop-mail --status prints, with
        only the bench's Python faked."""
        with tempfile.TemporaryDirectory() as folder:
            tmp = pathlib.Path(folder)
            write_site(tmp / "bench", SITE, {"murzak_web_account": ACCOUNT})
            (tmp / "stub").mkdir()
            (tmp / "stub" / "frappe.py").write_text(FRAPPE_STATUS_STUB, encoding="utf-8")
            python = tmp / "bench" / "env" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_bytes(('#!/usr/bin/env bash\nexec "%s" -B "$@"\n'
                                % pathlib.Path(sys.executable).as_posix()).encode())
            python.chmod(0o755)
            user = subprocess.run([BASH, "-c", "id -un"], capture_output=True, check=True)
            real = ('if [ "$1" = --status ]; then\n'
                    '  echo "ran murzak-shop-mail $*" >&2\n'
                    f'  exec "{pathlib.Path(BASH).as_posix()}" '
                    f'"{(BIN / "murzak-shop-mail").as_posix()}" "$@"\n'
                    "fi\n"
                    'echo "ran murzak-shop-mail $*"\n')
            env = {"HOME": tmp.as_posix(), "BENCH_DIR": (tmp / "bench").as_posix(),
                   "BENCH_USER": user.stdout.decode().strip(),
                   "PYTHONPATH": (tmp / "stub").as_posix()}
            default = tmp / "bench" / "sites" / SITE / "default.json"
            with mock.patch.dict(os.environ, env):
                for link in self.BRANCHES:
                    with self.subTest(link=link):
                        default.unlink(missing_ok=True)
                        calls, logs = self.shop_step(real, link)
                        self.assertEqual(calls, self.STATUS_READ + self.SHARED_WRITE, logs)
                        default.write_text(
                            json.dumps({"name": "My Gmail", "email_id": "me@gmail.com"}))
                        calls, logs = self.shop_step(real, link)
                        self.assertEqual(calls, self.STATUS_READ, logs)
                        self.assertIn("already has a sender", logs[0])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_an_erp_site_gets_no_fallback(self):
        calls, logs = self.shop_step(self.shop_mail(self.NO_SENDER), pos_host="")
        self.assertEqual((calls, logs), ([], []))

    @unittest.skipUnless(BASH, "bash is needed")
    def test_without_mail_link_a_pos_shop_still_uses_shop_mail(self):
        """It reads the sender first, and writes only where there is none."""
        err = self.provision({"murzak-shop-mail": self.shop_mail(self.NO_SENDER)}, self.POS)
        self.assertEqual(err.splitlines(), [
            *self.STATUS_READ, *self.SHARED_WRITE,
            f"log: NOTE: {SITE} had no sender; murzak-shop-mail gave it the shared one"])
        err = self.provision({"murzak-shop-mail": self.shop_mail(self.OWN_SENDER)}, self.POS)
        self.assertEqual(err.splitlines(), [
            *self.STATUS_READ, f"log: NOTE: {SITE} already has a sender; left as it is"])

    @unittest.skipUnless(BASH, "bash is needed")
    def test_without_mail_link_an_erp_site_gets_no_mail_step(self):
        self.assertEqual(self.provision({"murzak-shop-mail": 1}), "")


if __name__ == "__main__":
    unittest.main()
