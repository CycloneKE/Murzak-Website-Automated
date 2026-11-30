"""Tests for deploy/vps/bin/murzak-mail-link.

No network and no server. Run with
    python deploy/vps/test/mail_link_test.py -v
"""
import email.message
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import traceback
import unittest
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
        self.aside = self.folder / "mail-link.json.corrupt"
        self.logs = []

    def state(self):
        return ml.State(self.path, self.logs.append)

    def test_state_round_trip_and_corrupt_file(self):
        st = self.state()
        st.put("s", {"emailId": "e"})
        self.assertEqual(self.state().get("s"), {"emailId": "e"})
        self.path.write_text("{not json")
        self.assertIsNone(self.state().get("s"))
        self.assertTrue(self.aside.exists())
        self.assertEqual(self.aside.read_text(), "{not json")
        self.assertEqual(len(self.logs), 1)
        self.assertIn("mail-link.json.corrupt", self.logs[0])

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

    def test_unreadable_file_is_set_aside(self):
        self.path.mkdir()  # reading a directory fails on every platform
        self.assertIsNone(self.state().get("s"))
        self.assertTrue(self.aside.is_dir())
        self.assertEqual(len(self.logs), 1)

    def test_put_after_a_corrupt_file(self):
        self.path.write_text("{not json")
        self.state().put("s", {"emailId": "e"})
        self.assertEqual(self.state().get("s"), {"emailId": "e"})
        self.assertTrue(self.aside.exists())

    def test_a_file_that_cannot_be_moved_is_still_treated_as_empty(self):
        self.path.write_text("{not json")
        self.aside.mkdir()
        (self.aside / "in-the-way").write_text("x")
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

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX only")
    def test_file_is_private(self):
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        for _ in range(2):  # new file, then a replaced one
            self.state().put("s", {"emailId": "e"})
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
