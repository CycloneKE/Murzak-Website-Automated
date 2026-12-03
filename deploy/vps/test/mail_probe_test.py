"""Tests for deploy/vps/bin/murzak-mail-probe.

No network: Stalwart and SMTP are the fakes below. Run with
    python deploy/vps/test/mail_probe_test.py -v
"""
import base64
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import smtplib
import ssl
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"

sys.dont_write_bytecode = True  # keep __pycache__ out of deploy/vps/bin
loader = importlib.machinery.SourceFileLoader("mail_probe", str(BIN / "murzak-mail-probe"))
spec = importlib.util.spec_from_loader("mail_probe", loader)
probe = importlib.util.module_from_spec(spec)
sys.modules["mail_probe"] = probe
loader.exec_module(probe)

API_KEY = "API-KEY-q7Zr-0123456789abcdef"
API_USER = "admin-api"
OTHER_HASH = "$argon2id$v=19$REAL-CUSTOMER-HASH-VALUE"
OWNER = "owner@mailprobe.example.com"


def b64(text):
    return base64.b64encode(text.encode()).decode()


class FakeStalwart:
    """In-memory stand-in for the JMAP management API and the submission port.

    It holds one pre-existing customer domain, mailbox and admin app password, so
    tests can prove the probe never changes or reports them.
    """

    def __init__(self, **opts):
        self.alias_accepts = opts.get("alias_accepts", {("patch", "enabled")})
        self.app_mode = opts.get("app_mode", "object")  # object | credentials | wrong_account | none
        self.reset_drops = opts.get("reset_drops", False)
        self.fail_destroy = set(opts.get("fail_destroy", ()))  # method names
        self.fail_create = set(opts.get("fail_create", ()))  # method names
        self.delete_ignored = opts.get("delete_ignored", False)  # says ok, keeps the secret
        self.hooks = {}  # name -> callable
        self.domains = {"d-real": {"id": "d-real", "name": "customer.co.ke", "description": "murzak-order:SO-REAL"}}
        self.accounts = {
            "a-real": {
                "id": "a-real", "name": "jane", "domainId": "d-real", "emailAddress": "jane@customer.co.ke",
                "credentials": {"0": {"@type": "Password", "secret": OTHER_HASH}}, "aliases": {},
            }
        }
        self.app_passwords = {
            "p-real": {"id": "p-real", "accountId": "a-admin", "description": "admin's own", "secret": "keep-me-secret-123"}
        }
        self.calls = []  # (method, args)
        self.created_ids = []
        self.secrets_seen = {API_KEY, b64(f"{API_USER}:{API_KEY}")}
        self.seq = 0
        self.after_delete = False
        # destroy honours accountId although create ignored it
        self.destroy_by_owner = opts.get("destroy_by_owner", False)
        # a map-form patch answers with the whole map, mailbox password first
        self.echo_password = opts.get("echo_password", False)
        # aliases/<n> replaces the whole alias map
        self.patch_replaces_map = opts.get("patch_replaces_map", False)
        self.refuse_reseed = opts.get("refuse_reseed", False)  # a lost alias cannot come back
        self.refuse_alias_names = set(opts.get("refuse_alias_names", ()))
        self.lost_alias = False
        self.alias_updates = []  # (alias names before, patch)
        self.listening = set(opts.get("listening", (465, 587)))
        self.reject_sender = opts.get("reject_sender", False)
        self.connections = []  # (port, security) for every SMTP connection tried

    def next_id(self, prefix):
        self.seq += 1
        ident = f"{prefix}-{self.seq}"
        self.created_ids.append(ident)
        return ident

    def new_secret(self):
        self.seq += 1
        secret = f"srv-app-secret-{self.seq}-Zk9QmWx4"
        self.secrets_seen.add(secret)
        return secret

    # ---- management API ----
    def http(self, url, headers, body):
        method, args, tag = body["methodCalls"][0]
        args = copy.deepcopy(args)
        self.calls.append((method, args))
        if "http" in self.hooks:
            self.hooks["http"](method, args, headers)
        result = self.dispatch(method, args)
        if result is None:
            return 200, {"methodResponses": [["error", {"type": "unknownMethod", "description": f"no {method}"}, tag]]}
        return 200, {"methodResponses": [[method, copy.deepcopy(result), tag]], "sessionState": "s1"}

    def dispatch(self, method, args):
        if method == "x:Domain/get":
            return self.get(self.domains, args)
        if method == "x:Account/get":
            return self.get(self.accounts, args)
        if method == "x:Domain/set":
            return self.domain_set(args)
        if method == "x:Account/set":
            return self.account_set(args)
        if method.startswith("x:AppPassword/"):
            if self.app_mode not in ("object", "wrong_account"):
                return None
            return self.app_password(method.split("/")[1], args)
        return None

    def get(self, store, args):
        ids = args.get("ids")
        picked = list(store.values()) if ids is None else [store[i] for i in ids if i in store]
        return {"list": picked, "notFound": []}

    def domain_set(self, args):
        out = {}
        for key, obj in args.get("create", {}).items():
            if "x:Domain/set" in self.fail_create:
                out.setdefault("notCreated", {})[key] = {"type": "invalidProperties", "description": "rejected"}
            elif any(d["name"] == obj["name"] for d in self.domains.values()):
                out.setdefault("notCreated", {})[key] = {"type": "alreadyExists"}
            else:
                ident = self.next_id("d")
                self.domains[ident] = {"id": ident, **obj}
                out.setdefault("created", {})[key] = {"id": ident}
        for ident in args.get("destroy", []):
            linked = any(a["domainId"] == ident for a in self.accounts.values())
            if "x:Domain/set" in self.fail_destroy or linked:
                out.setdefault("notDestroyed", {})[ident] = {"type": "objectIsLinked"}
            elif self.domains.pop(ident, None) is None:
                out.setdefault("notDestroyed", {})[ident] = {"type": "notFound"}
            else:
                out.setdefault("destroyed", []).append(ident)
        return out

    def account_set(self, args):
        out = {}
        for key, obj in args.get("create", {}).items():
            secret = obj["credentials"]["0"]["secret"]
            self.secrets_seen.add(secret)
            if "x:Account/set" in self.fail_create:
                out.setdefault("notCreated", {})[key] = {
                    "type": "invalidProperties", "description": f"weak secret {secret}"}
                continue
            ident = self.next_id("a")
            domain = self.domains[obj["domainId"]]["name"]
            self.accounts[ident] = {"id": ident, **obj, "emailAddress": f"{obj['name']}@{domain}", "aliases": {}}
            out.setdefault("created", {})[key] = {"id": ident}
        for ident, patch in args.get("update", {}).items():
            error, server_set = self.patch_account(ident, patch)
            if error:
                # a server that echoes the request back, secrets and API key included
                out.setdefault("notUpdated", {})[ident] = {
                    "type": error, "description": f"bad patch {json.dumps(patch)} from Bearer {API_KEY}"}
            else:
                out.setdefault("updated", {})[ident] = server_set
        for ident in args.get("destroy", []):
            if "x:Account/set" in self.fail_destroy:
                out.setdefault("notDestroyed", {})[ident] = {"type": "forbidden"}
            elif self.accounts.pop(ident, None) is None:
                out.setdefault("notDestroyed", {})[ident] = {"type": "notFound"}
            else:
                self.app_passwords = {k: v for k, v in self.app_passwords.items() if v["accountId"] != ident}
                out.setdefault("destroyed", []).append(ident)
        return out

    def patch_account(self, ident, patch):
        account = self.accounts[ident]
        server_set = {}
        if any(path.startswith("aliases") for path in patch):
            self.alias_updates.append(({a["name"] for a in account["aliases"].values()}, copy.deepcopy(patch)))
        for path, value in patch.items():
            head, _, index = path.partition("/")
            if head == "aliases":
                if index and value is None:
                    account["aliases"].pop(index, None)
                    continue
                form = "patch" if index else "map"
                entries = [value] if index else list(value.values())
                for entry in entries:
                    fields = {f for f in ("enabled", "enable") if f in entry}
                    if not any((form, f) in self.alias_accepts for f in fields):
                        return "invalidProperties", None
                    if entry["name"] in self.refuse_alias_names:
                        return "forbidden", None
                    if self.refuse_reseed and self.lost_alias and entry["name"] == "keep":
                        return "forbidden", None
                before = {a["name"] for a in account["aliases"].values()}
                if not index:
                    account["aliases"] = value
                elif self.patch_replaces_map:
                    account["aliases"] = {index: value}
                else:
                    account["aliases"][index] = value
                if before - {a["name"] for a in account["aliases"].values()} - {"accounts"}:
                    self.lost_alias = True
            elif head == "credentials":
                if not index:
                    for entry in value.values():
                        if entry["@type"] == "AppPassword" and self.app_mode != "credentials":
                            return "invalidPatch", None
                        if entry["@type"] == "AppPassword":
                            entry.setdefault("secret", self.new_secret())
                            entry.setdefault("credentialId", self.next_id("c"))
                        self.secrets_seen.add(entry.get("secret", API_KEY))
                    if self.echo_password:
                        server_set[path] = value
                    if self.reset_drops:
                        self.app_passwords = {k: v for k, v in self.app_passwords.items() if v["accountId"] != ident}
                        account["credentials"] = value
                    else:
                        account["credentials"].update(value)
                elif value is not None and self.echo_password:
                    return "invalidPatch", None
                elif value is None:
                    if self.app_mode != "credentials":
                        return "invalidPatch", None
                    if not self.delete_ignored:
                        account["credentials"].pop(index, None)
                    self.after_delete = True
                else:
                    if self.app_mode != "credentials":
                        return "invalidPatch", None
                    entry = {**value, "credentialId": self.next_id("c")}
                    entry.setdefault("secret", self.new_secret())
                    self.secrets_seen.add(entry["secret"])
                    account["credentials"][index] = entry
                    server_set[path] = {"credentialId": entry["credentialId"], "secret": entry["secret"]}
            else:
                return "invalidProperties", None
        return None, server_set or None

    def app_password(self, verb, args):
        account = "a-admin" if self.app_mode == "wrong_account" else args.get("accountId")
        if self.destroy_by_owner and "destroy" in args:
            account = args.get("accountId", "a-admin")
        mine = {k: v for k, v in self.app_passwords.items() if v["accountId"] == account}
        if verb == "get":
            return self.get(mine, args)
        if verb == "query":
            return {"ids": list(mine)}
        out = {}
        for key, obj in args.get("create", {}).items():
            if "x:AppPassword/set" in self.fail_create:
                out.setdefault("notCreated", {})[key] = {"type": "forbidden"}
                continue
            ident, secret = self.next_id("p"), self.new_secret()
            self.app_passwords[ident] = {"id": ident, "accountId": account, "secret": secret, **obj}
            out.setdefault("created", {})[key] = {"id": ident, "secret": secret}
        for ident in args.get("destroy", []):
            if "x:AppPassword/set" in self.fail_destroy:
                out.setdefault("notDestroyed", {})[ident] = {"type": "forbidden"}
            elif ident not in mine:
                out.setdefault("notDestroyed", {})[ident] = {"type": "notFound"}
            else:
                if not self.delete_ignored:
                    del self.app_passwords[ident]
                self.after_delete = True
                out.setdefault("destroyed", []).append(ident)
        return out

    # ---- submission port ----
    def secrets_for(self, address):
        for ident, account in self.accounts.items():
            if account["emailAddress"] == address:
                own = [c.get("secret") for c in account["credentials"].values()]
                own += [p["secret"] for p in self.app_passwords.values() if p["accountId"] == ident]
                return account, own
        return None, []

    def smtp(self, host, port, timeout=None, context=None):
        """A context means implicit TLS; without one the probe must STARTTLS."""
        implicit = context is not None
        self.connections.append((port, "ssl" if implicit else "starttls"))
        if "smtp" in self.hooks:
            self.hooks["smtp"]()
        if port not in self.listening:
            raise ConnectionRefusedError(f"nothing listens on {port}")
        if implicit != (port == 465):
            raise smtplib.SMTPServerDisconnected("wrong security for this port")
        if implicit:
            assert_verifying(context)
        return FakeSMTP(self, implicit)


def assert_verifying(context):
    assert context is not None and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname, \
        "TLS must verify the certificate"


class FakeSMTP:
    def __init__(self, server, implicit):
        self.server = server
        self.implicit = self.tls = implicit
        self.account = None

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        assert not self.implicit, "STARTTLS on an implicit TLS connection"
        assert_verifying(context)
        self.tls = True

    def login(self, user, password):
        assert self.tls, "AUTH before STARTTLS"
        self.server.secrets_seen.add(password)
        self.server.secrets_seen.add(b64(f"\0{user}\0{password}"))
        account, valid = self.server.secrets_for(user)
        if password not in valid:
            blob = b64(f"\0{user}\0{password}")
            raise smtplib.SMTPAuthenticationError(535, f"5.7.8 bad {password} AUTH PLAIN {blob}".encode())
        self.account = account

    def sendmail(self, sender, recipients, message):
        local = sender.split("@")[0]
        names = [self.account["name"]] + [a["name"] for a in self.account["aliases"].values()]
        if self.server.reject_sender or local not in names:
            raise smtplib.SMTPSenderRefused(501, b"5.5.4 not your address", sender)
        self.sent = (sender, recipients, message)
        self.server.sent = self.sent
        return {}

    def quit(self):
        pass

    def close(self):
        pass


class PureTest(unittest.TestCase):
    def test_report_never_contains_secrets(self):
        out = probe.redact({"a": "pw-123", "b": [{"c": "Bearer key-9"}]}, ["pw-123", "key-9"])
        self.assertNotIn("pw-123", json.dumps(out))
        self.assertNotIn("key-9", json.dumps(out))

    def test_gate_needs_alias_credential_submit_revoke(self):
        ok = {n: True for n in ("alias", "credential", "submit", "revoke")}
        self.assertEqual(probe.gate(ok), "pass")
        for n in ok:
            self.assertEqual(probe.gate({**ok, n: False}), "fail")

    def test_gate_fails_on_a_missing_step(self):
        self.assertEqual(probe.gate({"alias": True, "credential": True, "submit": True}), "fail")

    def test_redact_covers_keys_bytes_and_overlapping_secrets(self):
        out = probe.redact({"k-pw-123": b"x pw-123", "n": ("pw-123-longer", 5, None)}, ["pw-123", "pw-123-longer", ""])
        self.assertNotIn("pw-123", json.dumps(out))
        self.assertNotIn("longer", json.dumps(out))
        self.assertEqual(out["n"][1:], [5, None])


class RunCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conf = pathlib.Path(tmp.name) / "stalwart-admin.env"
        self.write_conf()
        old = os.environ.get("MURZAK_STALWART_ENV")
        os.environ["MURZAK_STALWART_ENV"] = str(self.conf)
        self.addCleanup(lambda: os.environ.pop("MURZAK_STALWART_ENV", None) if old is None
                        else os.environ.__setitem__("MURZAK_STALWART_ENV", old))

    def write_conf(self, auth="bearer", port=None):
        self.conf.write_text(
            "# test config\n"
            "STALWART_URL=https://stalwart.test\n"
            f"STALWART_API_KEY='{API_KEY}'\n"
            f"STALWART_AUTH={auth}\n"
            f"STALWART_API_USER={API_USER}\n"
            "MAIL_HOST=stalwart.test\n"
            + (f"MAIL_SMTP_PORT={port}\n" if port else ""),
            encoding="utf-8",
        )
        os.chmod(self.conf, 0o600)

    def run_probe(self, fake):
        out, err = io.StringIO(), io.StringIO()
        code = probe.main([], http=fake.http, smtp_factory=fake.smtp, stdout=out, stderr=err, sleep=lambda s: None)
        self.out, self.err = out.getvalue(), err.getvalue()
        report = json.loads(self.out)
        self.steps = {s["name"]: s for s in report["steps"]}
        return code, report

    def assert_clean(self, fake):
        self.assertEqual(list(fake.domains), ["d-real"])
        self.assertEqual(list(fake.accounts), ["a-real"])
        self.assertEqual(list(fake.app_passwords), ["p-real"])

    def assert_no_secrets(self, fake):
        both = self.out + self.err
        for secret in fake.secrets_seen:
            self.assertNotIn(secret, both)
        self.assertNotIn(OTHER_HASH, both)
        self.assertNotIn("keep-me-secret-123", both)
        self.assertNotIn("Authorization", both)

    def assert_only_created_destroyed(self, fake):
        for method, args in fake.calls:
            for ident in args.get("destroy", []):
                self.assertIn(ident, fake.created_ids, method)
            for ident in args.get("update", {}):
                self.assertIn(ident, fake.created_ids, method)


class HappyPathTest(RunCase):
    def test_passes_records_every_step_and_leaves_nothing(self):
        fake = FakeStalwart()
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"], report["leftBehind"]), (0, "pass", []))
        self.assertEqual([s["name"] for s in report["steps"]], list(probe.STEPS))
        for step in report["steps"]:
            self.assertEqual(set(("name", "ok", "request", "response", "note")) - set(step), set(), step["name"])
            self.assertTrue(step["ok"], f"{step['name']}: {step['note']}")
        self.assert_clean(fake)
        self.assert_only_created_destroyed(fake)
        self.assert_no_secrets(fake)

    def test_records_the_exact_working_requests(self):
        self.run_probe(FakeStalwart())
        call = lambda name: self.steps[name]["request"]["methodCalls"][0]
        self.assertEqual(call("domain_get")[0], "x:Domain/get")
        self.assertEqual(call("account_get")[0], "x:Account/get")
        self.assertIn("aliases/1", next(iter(call("alias")[1]["update"].values())))
        self.assertEqual(call("credential")[0], "x:AppPassword/set")
        self.assertEqual(call("credential_list")[0], "x:AppPassword/get")
        self.assertIn("destroy", call("revoke")[1])
        created = self.steps["credential"]["response"]["methodResponses"][0][1]["created"]["k1"]
        self.assertEqual(created["secret"], "<redacted>")

    def test_domain_create_never_asks_for_automatic_dns_or_dkim(self):
        fake = FakeStalwart()
        self.run_probe(fake)
        creates = [a["create"]["k1"] for m, a in fake.calls if m == "x:Domain/set" and "create" in a]
        self.assertTrue(creates)
        for obj in creates:
            self.assertEqual(obj["name"], "mailprobe.example.com")
            self.assertEqual(obj["dkimManagement"], {"@type": "Manual"})
            self.assertEqual(obj["dnsManagement"], {"@type": "Manual"})
            self.assertNotIn("Automatic", json.dumps(obj))

    def test_mail_stays_inside_the_probe_domain(self):
        fake = FakeStalwart()
        self.run_probe(fake)
        sender, recipients, message = fake.sent
        self.assertEqual((sender, recipients), ("accounts@mailprobe.example.com", [OWNER]))
        self.assertIn("From: accounts@mailprobe.example.com", message)

    def test_other_tenants_are_never_reported(self):
        self.run_probe(FakeStalwart())
        for text in ("customer.co.ke", "d-real", "a-real", "p-real", "SO-REAL"):
            self.assertNotIn(text, self.out + self.err)

    def test_basic_auth_and_echoing_server_leak_nothing(self):
        self.write_conf(auth="basic")
        fake = FakeStalwart(alias_accepts={("map", "enable")}, reset_drops=True)
        sent_headers = []
        fake.hooks["http"] = lambda m, a, headers: sent_headers.append(headers["Authorization"])
        code, report = self.run_probe(fake)
        self.assertEqual(sent_headers[0], "Basic " + b64(f"{API_USER}:{API_KEY}"))
        self.assertEqual(report["gate"], "pass")
        self.assert_no_secrets(fake)


class CandidateTest(RunCase):
    def test_every_rejected_alias_candidate_is_kept_with_its_error(self):
        fake = FakeStalwart(alias_accepts=set())
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (1, "fail"))
        accounts = [a for a in self.steps["alias"]["attempts"] if a["candidate"].startswith("accounts ")]
        self.assertEqual([a["candidate"] for a in accounts], [
            "accounts patch/enabled", "accounts patch/enable", "accounts map/enabled", "accounts map/enable"])
        for attempt in accounts:
            self.assertEqual(attempt["error"], "invalidProperties")
            self.assertIn("methodCalls", attempt["request"])
        self.assertFalse(self.steps["alias"]["ok"])
        self.assertFalse(self.steps["submit"]["ok"])  # the sender is refused without the alias
        self.assert_clean(fake)
        self.assert_no_secrets(fake)

    def test_index_map_keeps_the_existing_alias(self):
        fake = FakeStalwart(alias_accepts={("map", "enabled")})
        _, report = self.run_probe(fake)
        self.assertEqual(report["gate"], "pass")
        patch = next(iter(self.steps["alias"]["request"]["methodCalls"][0][1]["update"].values()))
        self.assertEqual([a["name"] for a in patch["aliases"].values()], ["keep", "accounts"])

    def test_falls_back_to_account_credentials(self):
        fake = FakeStalwart(app_mode="credentials")
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (0, "pass"), self.out)
        names = [a["candidate"] for a in self.steps["credential"]["attempts"]]
        self.assertEqual(names[0], "AppPassword/set")
        self.assertIn("credentials patch, server secret", names)
        self.assertEqual(self.steps["credential_list"]["request"]["methodCalls"][0][0], "x:Account/get")
        self.assert_clean(fake)
        self.assert_no_secrets(fake)

    def test_app_password_on_the_wrong_account_is_removed_and_gate_fails(self):
        fake = FakeStalwart(app_mode="wrong_account")
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (1, "fail"))
        self.assertIn("smtp auth rejected", json.dumps(self.steps["credential"]["attempts"]))
        self.assert_clean(fake)
        self.assert_only_created_destroyed(fake)

    def test_no_credential_support_records_every_candidate(self):
        fake = FakeStalwart(app_mode="none")
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (1, "fail"))
        attempts = self.steps["credential"]["attempts"]
        self.assertEqual(len(attempts), 5)
        self.assertTrue(all(a["error"] and a["request"] for a in attempts))
        for name in ("credential_list", "submit", "revoke"):
            self.assertFalse(self.steps[name]["ok"])
            self.assertIn("not run", self.steps[name]["note"])
        self.assert_clean(fake)


    def test_mailbox_password_in_an_answer_is_never_taken_for_the_app_secret(self):
        fake = FakeStalwart(app_mode="credentials", echo_password=True)
        _, report = self.run_probe(fake)
        self.assertIn("credentials map", self.steps["credential"]["note"])
        self.assertEqual(report["gate"], "pass", self.out)  # revoke proves it was not the password
        self.assert_clean(fake)
        self.assert_no_secrets(fake)

    def test_app_password_deleted_from_the_admin_account_when_destroy_needs_no_account(self):
        fake = FakeStalwart(app_mode="wrong_account", destroy_by_owner=True)
        _, report = self.run_probe(fake)
        self.assertEqual(report["leftBehind"], [])
        self.assert_clean(fake)
        self.assert_only_created_destroyed(fake)
        removal = self.steps["credential"]["attempts"][0]["removal"]
        self.assertEqual([a["error"] for a in removal], ["notFound", None])  # both are kept

    def test_the_read_that_yields_the_secret_is_recorded(self):
        fake = FakeStalwart()
        real = fake.app_password

        def secret_only_on_read(verb, args):
            out = real(verb, args)
            for made in out.get("created", {}).values():
                del made["secret"]
            return out

        fake.app_password = secret_only_on_read
        _, report = self.run_probe(fake)
        self.assertEqual(report["gate"], "pass", self.out)
        self.assertIn("x:AppPassword/get", self.steps["credential"]["note"])
        read = self.steps["credential"]["attempts"][0]["secretRead"]
        self.assertEqual(read["request"]["methodCalls"][0][0], "x:AppPassword/get")
        self.assert_no_secrets(fake)

    def test_attempts_survive_a_step_that_crashes(self):
        fake = FakeStalwart(alias_accepts=set())
        real = fake.account_set

        def odd_answer(args):
            if "aliases/1" in json.dumps(args) or "aliases/0" in json.dumps(args):
                if '"enable"' in json.dumps(args):
                    return {"notUpdated": ["not", "a", "map"]}
            return real(args)

        fake.account_set = odd_answer
        _, report = self.run_probe(fake)
        self.assertIn("probe error", self.steps["alias"]["note"])
        self.assertEqual(self.steps["alias"]["attempts"][0]["error"], "invalidProperties")
        self.assert_clean(fake)

    def test_a_second_ctrl_c_cannot_skip_cleanup(self):
        logged = []
        guard = probe.Interrupts(logged.append)
        with self.assertRaises(KeyboardInterrupt):
            guard.handle(2, None)
        guard.handle(2, None)  # ignored from here on
        self.assertEqual(len(logged), 1)


class RevokeTest(RunCase):
    def test_network_error_after_delete_is_not_proof(self):
        fake = FakeStalwart()

        def drop():
            if fake.after_delete:
                raise ConnectionRefusedError("refused")

        fake.hooks["smtp"] = drop
        code, report = self.run_probe(fake)
        self.assertFalse(self.steps["revoke"]["ok"])
        self.assertEqual((code, report["gate"]), (1, "fail"))
        self.assert_clean(fake)

    def test_secret_that_still_works_after_delete_fails(self):
        fake = FakeStalwart(delete_ignored=True)
        _, report = self.run_probe(fake)
        self.assertFalse(self.steps["revoke"]["ok"])
        self.assertEqual(report["gate"], "fail")

    def test_auth_that_never_worked_is_not_proof(self):
        fake = FakeStalwart()

        def down():
            raise TimeoutError("timed out")

        fake.hooks["smtp"] = down
        _, report = self.run_probe(fake)
        self.assertFalse(self.steps["submit"]["ok"])
        self.assertFalse(self.steps["revoke"]["ok"])
        self.assertIn("did not work before deletion", self.steps["revoke"]["note"])
        self.assert_clean(fake)

    def test_reset_that_drops_the_credential_is_recorded_and_revoke_still_proven(self):
        fake = FakeStalwart(reset_drops=True)
        _, report = self.run_probe(fake)
        checks = self.steps["password_reset"]["checks"]
        self.assertEqual(checks["appPasswordAuth"], "auth_failed")
        self.assertTrue(checks["aliasSurvived"])
        self.assertTrue(self.steps["revoke"]["ok"])
        self.assertIn("fresh", self.steps["revoke"]["note"])
        # the attempt to remove the dropped one is kept too
        self.assertIn("notFound", [a["error"] for a in self.steps["revoke"]["attempts"]])
        self.assertEqual(report["gate"], "pass")
        self.assert_clean(fake)

    def test_reset_that_keeps_the_credential_is_recorded(self):
        self.run_probe(FakeStalwart())
        checks = self.steps["password_reset"]["checks"]
        self.assertEqual(checks, {"aliasSurvived": True, "appPasswordListed": True, "appPasswordAuth": "ok"})


ALL_ALIAS_SHAPES = {("patch", "enabled"), ("patch", "enable"), ("map", "enabled"), ("map", "enable")}


class AliasPreservationTest(RunCase):
    def assert_every_try_started_with_the_seed(self, fake):
        tries = [before for before, patch in fake.alias_updates
                 if '"name": "accounts"' in json.dumps(patch)]
        self.assertTrue(tries)
        for before in tries:
            self.assertEqual(before, {"keep"})

    def errors(self):
        return {a["candidate"]: a["error"] for a in self.steps["alias"]["attempts"]}

    def test_a_destructive_patch_form_is_never_recorded_as_working(self):
        fake = FakeStalwart(alias_accepts=ALL_ALIAS_SHAPES, patch_replaces_map=True)
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (0, "pass"), self.out)
        patch = next(iter(self.steps["alias"]["request"]["methodCalls"][0][1]["update"].values()))
        self.assertEqual(sorted(a["name"] for a in patch["aliases"].values()), ["accounts", "keep"])
        for name in ("accounts patch/enabled", "accounts patch/enable"):
            self.assertIn("removed an existing alias", self.errors()[name])
        self.assertIsNone(self.errors()["accounts map/enabled"])
        note = self.steps["alias"]["note"]
        self.assertIn("accounts patch/enabled, accounts patch/enable removed an existing alias", note)
        self.assertIn("re-seeded", note)
        self.assertTrue(any(c.startswith("re-seed") for c in self.errors()))
        self.assert_every_try_started_with_the_seed(fake)
        self.assert_clean(fake)

    def test_only_destructive_shapes_fails_the_step_and_records_no_working_request(self):
        fake = FakeStalwart(alias_accepts={("patch", "enabled"), ("patch", "enable")}, patch_replaces_map=True)
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (1, "fail"))
        self.assertFalse(self.steps["alias"]["ok"])
        self.assertIsNone(self.steps["alias"]["request"])
        self.assertIsNone(self.steps["alias"]["response"])
        self.assertIn("removed an existing alias", self.steps["alias"]["note"])
        self.assert_every_try_started_with_the_seed(fake)
        self.assert_clean(fake)

    def test_stops_when_the_seeded_alias_cannot_be_put_back(self):
        fake = FakeStalwart(alias_accepts=ALL_ALIAS_SHAPES, patch_replaces_map=True, refuse_reseed=True)
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (1, "fail"))
        self.assertIn("could not put the earlier aliases back", self.steps["alias"]["note"])
        tried = list(self.errors())
        self.assertIn("accounts patch/enabled", tried)
        self.assertNotIn("accounts patch/enable", tried)
        self.assertTrue(any(c.startswith("re-seed") for c in tried))
        self.assertIsNone(self.steps["alias"]["request"])
        self.assert_clean(fake)

    def test_without_a_seeded_alias_preservation_is_unproven_and_fails(self):
        fake = FakeStalwart(refuse_alias_names={"keep"})
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (1, "fail"))
        self.assertFalse(self.steps["alias"]["ok"])
        self.assertIn("could not be tested", self.steps["alias"]["note"])
        self.assertIsNone(self.errors()["accounts patch/enabled"])  # still tried and kept
        self.assert_clean(fake)


class ScopedIds(FakeStalwart):
    """App password ids are per account: the admin owns a password with the same id."""

    def __init__(self, destroy_error="notFound", admin_has_it=True, **opts):
        super().__init__(**opts)
        self.destroy_error, self.admin_has_it = destroy_error, admin_has_it
        self.admin, self.caller_calls = {}, []

    def app_password(self, verb, args):
        if "accountId" not in args:  # the caller's own account
            self.caller_calls.append((verb, args))
            if verb == "get":
                return {"list": [dict(self.admin[i]) for i in args["ids"] if i in self.admin]}
            for ident in args.get("destroy", []):
                self.admin.pop(ident, None)
            return {"destroyed": args.get("destroy", [])}
        if "destroy" in args:
            return {"notDestroyed": {i: {"type": self.destroy_error} for i in args["destroy"]}}
        out = super().app_password(verb, args)
        for made in out.get("created", {}).values():
            if self.admin_has_it:
                self.admin[made["id"]] = {"id": made["id"], "description": "backend API access",
                                          "secret": "admin-backend-key-9f"}
        return out

    def secrets_for(self, address):
        account, _ = super().secrets_for(address)
        return account, []  # every login is refused, so nothing is ever seen working


class AdminPasswordTest(RunCase):
    def test_an_admin_password_with_the_same_id_is_never_deleted(self):
        fake = ScopedIds()
        code, report = self.run_probe(fake)
        self.assertEqual(code, 3)
        self.assertTrue(fake.caller_calls)
        self.assertEqual({verb for verb, _ in fake.caller_calls}, {"get"})
        self.assertEqual(len(fake.admin), 2)
        self.assertIn("appPassword", [item["kind"] for item in report["leftBehind"]])
        self.assertNotIn("backend API access", self.out + self.err)
        self.assertNotIn("admin-backend-key-9f", self.out + self.err)

    def test_nothing_is_destroyed_when_the_caller_account_does_not_show_it(self):
        fake = ScopedIds(admin_has_it=False)
        code, _ = self.run_probe(fake)
        self.assertEqual(code, 3)
        self.assertEqual({verb for verb, _ in fake.caller_calls}, {"get"})

    def test_the_caller_account_is_untouched_unless_the_answer_was_notFound(self):
        for refusal in ("forbidden", "invalidArguments"):
            with self.subTest(refusal):
                fake = ScopedIds(destroy_error=refusal)
                code, _ = self.run_probe(fake)
                self.assertEqual((code, fake.caller_calls), (3, []))
                self.assertEqual(len(fake.admin), 2)


class SmtpRouteTest(RunCase):
    def ports(self, fake):
        return [port for port, _ in fake.connections]

    def test_465_with_implicit_tls_is_the_default(self):
        fake = FakeStalwart()
        _, report = self.run_probe(fake)
        self.assertEqual(report["smtp"], {"port": 465, "security": "ssl"})
        self.assertEqual(set(fake.connections), {(465, "ssl")})
        self.assertEqual((self.steps["submit"]["request"]["port"], self.steps["submit"]["request"]["security"]),
                         (465, "ssl"))

    def test_falls_back_to_587_starttls_and_stays_there(self):
        fake = FakeStalwart(listening={587})
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (0, "pass"), self.out)
        self.assertEqual(report["smtp"], {"port": 587, "security": "starttls"})
        self.assertEqual(self.ports(fake)[0], 465)
        self.assertEqual(set(self.ports(fake)[1:]), {587})  # 465 is not tried again
        self.assertEqual(self.steps["submit"]["request"]["port"], 587)
        failed = self.steps["submit"]["response"]["connectionFailures"]
        self.assertEqual([(f["port"], f["security"]) for f in failed], [(465, "ssl")])
        self.assertIn("ConnectionRefusedError", failed[0]["error"])

    def test_a_configured_587_is_tried_first_then_465(self):
        self.write_conf(port=587)
        fake = FakeStalwart(listening={465})
        _, report = self.run_probe(fake)
        self.assertEqual(report["smtp"], {"port": 465, "security": "ssl"})
        self.assertEqual(fake.connections[:2], [(587, "starttls"), (465, "ssl")])

    def test_no_route_reports_null_and_both_errors(self):
        fake = FakeStalwart(listening=set())
        _, report = self.run_probe(fake)
        self.assertIsNone(report["smtp"])
        self.assertEqual(report["gate"], "fail")
        for port in ("465", "587"):
            self.assertIn(f"nothing listens on {port}", self.steps["submit"]["note"])
        self.assert_clean(fake)

    def test_a_certificate_error_moves_on_without_dropping_verification(self):
        fake = FakeStalwart()
        real = fake.smtp

        def bad_certificate(host, port, timeout=None, context=None):
            if port == 465:
                assert_verifying(context)
                raise ssl.SSLCertVerificationError("certificate verify failed")
            return real(host, port, timeout=timeout, context=context)

        fake.smtp = bad_certificate
        _, report = self.run_probe(fake)
        self.assertEqual(report["smtp"], {"port": 587, "security": "starttls"})

    def test_a_refused_login_does_not_try_the_other_port(self):
        fake = FakeStalwart(app_mode="wrong_account")
        _, report = self.run_probe(fake)
        self.assertEqual(set(self.ports(fake)), {465})
        self.assertIsNone(report["smtp"])

    def test_a_refused_sender_does_not_try_the_other_port(self):
        fake = FakeStalwart(reject_sender=True)
        _, report = self.run_probe(fake)
        self.assertFalse(self.steps["submit"]["ok"])
        self.assertEqual(set(self.ports(fake)), {465})
        self.assertEqual(report["smtp"], {"port": 465, "security": "ssl"})  # the login worked

    def test_revoke_proof_never_moves_to_another_port(self):
        fake = FakeStalwart()

        def close_465_after_delete():
            if fake.after_delete:
                fake.listening = {587}

        fake.hooks["smtp"] = close_465_after_delete
        _, report = self.run_probe(fake)
        self.assertFalse(self.steps["revoke"]["ok"])
        self.assertEqual(set(self.ports(fake)), {465})
        self.assertEqual(report["smtp"], {"port": 465, "security": "ssl"})

    def test_default_factory_picks_the_tls_style(self):
        with mock.patch.object(probe.smtplib, "SMTP") as plain, \
                mock.patch.object(probe.smtplib, "SMTP_SSL") as implicit:
            context = ssl.create_default_context()
            probe.open_smtp("h", 465, timeout=1, context=context)
            probe.open_smtp("h", 587, timeout=1)
        implicit.assert_called_once_with("h", 465, timeout=1, context=context)
        plain.assert_called_once_with("h", 587, timeout=1)


class SafetyTest(RunCase):
    def test_aborts_before_creating_when_the_domain_exists(self):
        fake = FakeStalwart()
        fake.domains["d-old"] = {"id": "d-old", "name": "MailProbe.Example.com"}
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"]), (2, "fail"))
        self.assertEqual({m.split("/")[1] for m, _ in fake.calls} - {"get", "query"}, set())
        self.assertIn("already exists", self.steps["domain"]["note"])
        self.assertEqual([s["name"] for s in report["steps"]], list(probe.STEPS))
        for name in probe.STEPS[1:-1]:
            self.assertFalse(self.steps[name]["ok"])
            self.assertIn("not run", self.steps[name]["note"])
        self.assertIn("d-old", fake.domains)

    def test_aborts_when_the_domain_list_cannot_be_read(self):
        fake = FakeStalwart()
        fake.dispatch = lambda method, args: None
        code, _ = self.run_probe(fake)
        self.assertEqual(code, 2)
        self.assertEqual([m for m, _ in fake.calls if m.endswith("/set")], [])

    def test_failed_step_marks_dependants_and_still_cleans_up(self):
        fake = FakeStalwart(fail_create={"x:Account/set"})
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["leftBehind"]), (1, []))
        self.assertEqual(len(self.steps["account"]["attempts"]), 2)
        for name in ("alias", "account_get", "credential", "credential_list", "submit", "password_reset", "revoke"):
            self.assertFalse(self.steps[name]["ok"])
            self.assertIn("not run", self.steps[name]["note"])
        self.assert_clean(fake)
        self.assert_no_secrets(fake)

    def test_cleanup_runs_after_ctrl_c(self):
        fake = FakeStalwart()

        def interrupt():
            raise KeyboardInterrupt

        fake.hooks["smtp"] = interrupt
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["leftBehind"]), (1, []))
        self.assertTrue(self.steps["cleanup"]["ok"])
        self.assertIn("interrupted", self.steps["revoke"]["note"])
        self.assert_clean(fake)
        self.assert_only_created_destroyed(fake)

    def test_signal_during_a_create_waits_for_the_id(self):
        for created_by in ("x:Domain/set", "x:Account/set", "x:AppPassword/set"):
            with self.subTest(created_by):
                fake = FakeStalwart()
                answer = fake.http

                def http(url, headers, body):
                    reply = answer(url, headers, body)  # the server has made it
                    method, args, _ = body["methodCalls"][0]
                    if method == created_by and "create" in args:
                        probe.signal.raise_signal(probe.signal.SIGINT)
                    return reply

                fake.http = http
                code, report = self.run_probe(fake)
                self.assertEqual((code, report["leftBehind"]), (1, []))
                self.assertIn("interrupted", self.steps["submit"]["note"])
                self.assert_clean(fake)
                self.assert_only_created_destroyed(fake)

    def test_signal_during_cleanup_does_not_stop_it(self):
        fake = FakeStalwart()

        def signal_during_destroy(method, args, headers):
            if args.get("destroy"):
                probe.signal.raise_signal(probe.signal.SIGINT)

        fake.hooks["http"] = signal_during_destroy
        _, report = self.run_probe(fake)
        self.assertEqual(report["leftBehind"], [])
        self.assert_clean(fake)

    def test_cleanup_failure_says_what_is_left_and_still_tries_the_rest(self):
        fake = FakeStalwart(fail_destroy={"x:Account/set"})
        code, report = self.run_probe(fake)
        self.assertEqual(code, 3)
        self.assertFalse(self.steps["cleanup"]["ok"])
        self.assertEqual(sorted(item["kind"] for item in report["leftBehind"]), ["account", "domain"])
        self.assertEqual({item["id"] for item in report["leftBehind"]} - set(fake.created_ids), set())
        self.assertIn("LEFT BEHIND", self.err)
        destroyed = [m for m, a in fake.calls if a.get("destroy")]
        self.assertEqual(destroyed[-1], "x:Domain/set")
        self.assert_only_created_destroyed(fake)

    def test_unanswered_create_is_reported_and_exception_text_is_redacted(self):
        fake = FakeStalwart()

        def lose_answer(method, args, headers):
            if method == "x:Domain/set" and "create" in args:
                fake.dispatch(method, args)  # the server did it; the answer is lost
                raise urllib.error.URLError(f"reset while sending {headers['Authorization']}")

        fake.hooks["http"] = lose_answer
        code, report = self.run_probe(fake)
        self.assertEqual(code, 3)
        self.assertIn("mailprobe.example.com", json.dumps(report["leftBehind"]))
        self.assertIn("URLError", self.steps["domain"]["note"] + json.dumps(self.steps["domain"]["attempts"]))
        self.assertEqual([a for m, a in fake.calls if a.get("destroy")], [])  # no id of ours, no delete
        self.assert_no_secrets(fake)

    def test_unexpected_crash_prints_no_secret_and_still_cleans_up(self):
        fake = FakeStalwart()

        def crash():
            raise ValueError(f"boom {API_KEY}")

        fake.hooks["smtp"] = crash
        _, report = self.run_probe(fake)
        self.assertEqual(report["leftBehind"], [])
        self.assert_clean(fake)
        self.assert_no_secrets(fake)

    def test_missing_config_changes_nothing(self):
        self.conf.write_text("STALWART_URL=https://stalwart.test\n", encoding="utf-8")
        os.chmod(self.conf, 0o600)
        fake = FakeStalwart()
        code, report = self.run_probe(fake)
        self.assertEqual((code, report["gate"], fake.calls), (2, "fail", []))
        self.assertIn("STALWART_API_KEY", self.err)

    @unittest.skipUnless(os.name == "posix", "file modes are only meaningful on posix")
    def test_readable_config_is_refused(self):
        os.chmod(self.conf, 0o644)
        fake = FakeStalwart()
        code, _ = self.run_probe(fake)
        self.assertEqual((code, fake.calls), (2, []))


if __name__ == "__main__":
    unittest.main()
