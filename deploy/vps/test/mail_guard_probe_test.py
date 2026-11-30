"""Tests for deploy/vps/bin/murzak-mail-guard-probe, against an in-memory Stalwart.

No network. Run with
    python deploy/vps/test/mail_guard_probe_test.py -v
"""
import base64
import copy
import imaplib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import re
import smtplib
import sys
import unittest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
sys.dont_write_bytecode = True  # keep __pycache__ out of deploy/vps/bin
loader = importlib.machinery.SourceFileLoader("mail_guard_probe", str(BIN / "murzak-mail-guard-probe"))
spec = importlib.util.spec_from_loader("mail_guard_probe", loader)
probe = importlib.util.module_from_spec(spec)
sys.modules["mail_guard_probe"] = probe
loader.exec_module(probe)

API_KEY = "fake-admin-api-key-7Hq2"
OTHER_SECRET = "unrelated-container-secret-3x9"
DOMAIN = probe.DOMAIN
CUSTOM = {"@type": "Custom", "disabledPermissions": {"emailSend": True}}


class World:
    """Accounts, mailboxes and the rules the fake server enforces.

    accepted: permission @types the server stores; anything else is refused.
    blocks: @type -> set of permissions it really turns off ("emailSend", "authenticate").
    """

    def __init__(self, accepted=("Inherit", "Custom"), blocks=None, rate_limit="honoured",
                 alias_mode="map", refuse_quotas=False, refuse_create=False):
        self.accounts = {"x1": {"id": "x1", "name": "customer", "domainId": "c",
                                "emailAddress": "customer@client.invalid", "aliases": {},
                                "roles": {"@type": "User"}, "permissions": {"@type": "Inherit"}}}
        self.domains = {"b": "murzaktech.tech", "c": DOMAIN}
        self.passwords = {}
        self.mailboxes = {}
        self.accepted = set(accepted)
        self.blocks = blocks if blocks is not None else {"Custom": {"emailSend"}}
        # "honoured" | "ignored" | "refused" | "dropped" (accepted, not kept)
        # | "delayed" (over the limit: accepted, delivered DELAY seconds later) | "held"
        self.rate_limit = rate_limit
        self.alias_mode = alias_mode  # "map": any aliases map | "set": {address: true} | "reject"
        self.refuse_quotas = refuse_quotas
        self.refuse_create = refuse_create
        self.create_id_override = {}  # account name -> id the create answers with
        self.clock = Clock()
        self.login_failures = 0
        self.sent_count = {}
        self.calls = []
        self.fail = {}  # method -> http status
        self.next_id = 0
        self.refuse_destroy = False
        self.echo_key_in_errors = False

    # -- JMAP

    def http(self, url, headers, body):
        assert url.endswith("/jmap")
        self.headers = headers
        method, args, _ = body["methodCalls"][0]
        self.calls.append((method, copy.deepcopy(args)))
        if method in self.fail:
            return self.fail[method], "boom " + API_KEY
        handler = {"x:Domain/get": self.domain_get, "x:Account/get": self.account_get,
                   "x:Account/set": self.account_set, "x:Role/get": self.role_get}[method]
        return 200, {"methodResponses": [[method, handler(args), "c0"]]}

    def domain_get(self, args):
        return {"list": [{"id": i, "name": n} for i, n in self.domains.items()]}

    def role_get(self, args):
        return {"list": [{"id": "b", "description": "User",
                          "enabledPermissions": {"authenticate": True, "emailSend": True,
                                                 "emailReceive": True},
                          "disabledPermissions": {}}]}

    def account_get(self, args):
        ids = args.get("ids")
        return {"list": [copy.deepcopy(a) for i, a in self.accounts.items()
                         if ids is None or i in ids]}

    def account_set(self, args):
        result = {}
        for key, obj in args.get("create", {}).items():
            # As live Stalwart v0.16.27 answered on 2026-11-25.
            if obj.get("@type") != "User":
                result.setdefault("notCreated", {})[key] = {
                    "type": "invalidPatch", "properties": [""],
                    "description": "Missing or invalid '@type' property in object"}
                continue
            if self.refuse_quotas and "quotas" in obj:
                result.setdefault("notCreated", {})[key] = {
                    "type": "invalidProperties", "properties": ["quotas"],
                    "description": "Invalid quota type"}
                continue
            if self.refuse_create:
                result.setdefault("notCreated", {})[key] = {
                    "type": "forbidden", "description": "attempt with " + ",".join(sorted(obj))}
                continue
            if obj["name"] in self.create_id_override:
                result.setdefault("created", {})[key] = {"id": self.create_id_override[obj["name"]]}
                continue
            self.next_id += 1
            ident = "p%d" % self.next_id
            secret = obj["credentials"]["0"]["secret"]
            address = "%s@%s" % (obj["name"], self.domains[obj["domainId"]])
            self.accounts[ident] = {"id": ident, "name": obj["name"], "domainId": obj["domainId"],
                                    "emailAddress": address, "aliases": {},
                                    "roles": {"@type": "User"}, "permissions": {"@type": "Inherit"},
                                    "credentials": {"0": {"@type": "Password", "secret": "$hash"}}}
            self.passwords[address] = secret
            result.setdefault("created", {})[key] = {"id": ident}
        for ident, patch in args.get("update", {}).items():
            refused = None
            if ident not in self.accounts:
                refused = {"type": "notFound"}
            elif "permissions" in patch and patch["permissions"]["@type"] not in self.accepted:
                refused = {"type": "invalidProperties", "properties": ["permissions"],
                           "description": "unknown variant"
                           + (" " + API_KEY if self.echo_key_in_errors else "")}
            elif "outboundRateLimit" in patch and self.rate_limit == "refused":
                refused = {"type": "invalidProperties", "properties": ["outboundRateLimit"]}
            elif "aliases" in patch and (
                    self.alias_mode == "reject" or not isinstance(patch["aliases"], dict)
                    or (self.alias_mode == "set"
                        and not all(v is True for v in patch["aliases"].values()))):
                refused = {"type": "invalidProperties", "properties": ["aliases"]}
            elif any(k not in ("permissions", "outboundRateLimit", "aliases") for k in patch):
                refused = {"type": "invalidProperties", "properties": sorted(patch)}
            if refused:
                result.setdefault("notUpdated", {})[ident] = refused
            else:
                patch = copy.deepcopy(patch)
                if self.rate_limit == "dropped":
                    patch.pop("outboundRateLimit", None)
                self.accounts[ident].update(patch)
                result.setdefault("updated", {})[ident] = None
        for ident in args.get("destroy", []):
            if self.refuse_destroy or ident not in self.accounts:
                result.setdefault("notDestroyed", {})[ident] = {"type": "forbidden"}
            else:
                account = self.accounts.pop(ident)
                self.passwords.pop(account["emailAddress"], None)
                result.setdefault("destroyed", []).append(ident)
        return result

    # -- mail

    def account_for(self, address):
        return next((a for a in self.accounts.values() if a["emailAddress"] == address), None)

    def blocked(self, address, permission):
        account = self.account_for(address)
        return permission in self.blocks.get(account["permissions"]["@type"], set())

    def check_login(self, user, secret):
        ok = (self.passwords.get(user) == secret and self.account_for(user) is not None
              and not self.blocked(user, "authenticate"))
        self.login_failures += not ok
        return ok

    def deliver(self, sender, recipient, message, authenticated):
        if authenticated:
            if self.blocked(sender, "emailSend"):
                raise smtplib.SMTPSenderRefused(550, b"5.7.1 sending is disabled", sender)
            limit = self.account_for(sender).get("outboundRateLimit")
            self.sent_count[sender] = self.sent_count.get(sender, 0) + 1
            over = bool(limit) and self.sent_count[sender] > limit["perHour"]
            if over and self.rate_limit == "honoured":
                raise smtplib.SMTPDataError(452, b"4.4.5 rate limit exceeded")
            if over and self.rate_limit == "held":
                return
            if over and self.rate_limit == "delayed":
                return self.store(recipient, message, self.clock() + self.DELAY)
        self.store(recipient, message, self.clock())

    DELAY = 90  # longer than ARRIVAL_WAIT, shorter than the held re-check

    def store(self, recipient, message, visible_at):
        token = re.search(r"Subject: murzak-mail-guard-probe (\w+)", message).group(1)
        self.mailboxes.setdefault(recipient, []).append((token, visible_at))

    def visible(self, address):
        return [token for token, at in self.mailboxes.get(address, []) if at <= self.clock()]

    def smtp(self, host, port, timeout, context=None):
        return FakeSmtp(self, port)

    def imap(self, host, port, timeout, context):
        return FakeImap(self)


class FakeSmtp:
    def __init__(self, world, port):
        self.world, self.port, self.user = world, port, None

    def ehlo(self):
        return 250, b"ok"

    def has_extn(self, name):
        return name == "starttls"

    def starttls(self, context=None):
        return 220, b"ready"

    def login(self, user, secret):
        valid = self.world.check_login(user, secret)  # counts a failure itself
        if valid and self.world.blocked(user, "smtpLogin"):
            self.world.login_failures += 1
        if not valid or self.world.blocked(user, "smtpLogin"):
            # A server that echoes what it got must not leak it into the report.
            raise smtplib.SMTPAuthenticationError(
                535, ("5.7.8 bad credentials for %s %s %s" % (user, secret, base64.b64encode(
                    ("\0%s\0%s" % (user, secret)).encode()).decode())).encode())
        self.user = user

    def sendmail(self, sender, recipients, message):
        if self.port == 25 and getattr(self.world, "smtp_port25_refused", False):
            raise smtplib.SMTPSenderRefused(550, b"5.7.1 authenticate first", sender)
        if self.port != 25 and self.user is None:
            raise smtplib.SMTPSenderRefused(530, b"auth required", sender)
        for recipient in recipients:
            self.world.deliver(sender, recipient, message, authenticated=self.user is not None)
        return {}

    def quit(self):
        pass

    def close(self):
        pass


class FakeImap:
    def __init__(self, world):
        self.world, self.user = world, None

    def login(self, user, secret):
        if not self.world.check_login(user, secret):
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED %s" % secret)
        self.user = user

    def select(self, box, readonly=False):
        return "OK", [b"1"]

    def search(self, charset, criteria):
        token = re.search(r'"(\w+)"', criteria).group(1)
        found = token in self.world.visible(self.user)
        return "OK", [b"1" if found else b""]

    def logout(self):
        pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def container_runner(env_lines=None):
    env_lines = env_lines if env_lines is not None else [
        "STALWART_URL=https://stalwart.invalid", "STALWART_API_KEY=" + API_KEY,
        "MAIL_HOST=mail.invalid", "SMTP_PASS=" + OTHER_SECRET, "PATH=/usr/bin"]
    commands = []

    def run(argv):
        commands.append(argv)
        if argv[:2] == ["docker", "ps"]:
            return "stalwart-abc\n%s-20261124T204334\nother\n" % probe.PLATFORM_CONTAINER_PREFIX
        if argv[:2] == ["docker", "exec"]:
            return "\n".join(env_lines) + "\n"
        return None

    run.commands = commands
    return run


def run_probe(world, argv=(), run=None, sleep=None):
    out, err, clock = io.StringIO(), io.StringIO(), world.clock
    code = probe.main(list(argv), http=world.http, smtp_factory=world.smtp,
                      imap_factory=world.imap, run=run or container_runner(),
                      stdout=out, stderr=err, sleep=sleep or clock.sleep, clock=clock)
    text = out.getvalue()
    report = json.loads(text) if text.strip() else None
    return code, report, text + err.getvalue()


def sets(world):
    return [args for method, args in world.calls if method == "x:Account/set"]


def created_ids(world):
    return {"p%d" % n for n in range(1, world.next_id + 1)}


def generated_passwords(world):
    return [args["create"]["k1"]["credentials"]["0"]["secret"]
            for args in sets(world) if "create" in args]


class RefusalTest(unittest.TestCase):
    def test_refuses_when_a_probe_account_exists(self):
        for name in (probe.PROBE, probe.PROBE2):
            world = World()
            world.accounts["y1"] = {"id": "y1", "name": name, "domainId": "c",
                                    "emailAddress": "%s@%s" % (name, DOMAIN), "aliases": {}}
            code, report, _ = run_probe(world)
            self.assertEqual(code, 2)
            self.assertIn("already exists", report["refused"])
            self.assertEqual(sets(world), [])

    def test_refuses_when_a_probe_address_is_an_alias(self):
        world = World()
        world.accounts["x1"]["aliases"] = {"0": {"name": "GuardProbe", "domainId": "c"}}
        code, report, _ = run_probe(world)
        self.assertEqual(code, 2)
        self.assertEqual(sets(world), [])

    def test_refuses_when_the_account_list_cannot_be_read(self):
        world = World()
        world.fail["x:Account/get"] = 500
        code, report, output = run_probe(world)
        self.assertEqual(code, 2)
        self.assertIn("cannot read the account list", report["refused"])
        self.assertEqual(sets(world), [])
        self.assertNotIn(API_KEY, output)

    def test_refuses_when_the_domain_is_missing(self):
        world = World()
        del world.domains["c"]
        code, report, _ = run_probe(world)
        self.assertEqual(code, 2)
        self.assertEqual(sets(world), [])


class PauseLeverTest(unittest.TestCase):
    def test_finds_the_first_value_that_stops_sending_only(self):
        world = World()
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0, report["notes"])
        self.assertEqual(report["pauseValue"], CUSTOM)
        row = report["candidates"][0]
        self.assertEqual((row["stuck"], row["sendingBlocked"], row["stillReceives"],
                          row["restored"], row["sendsAfterRestore"]), (True,) * 5)
        self.assertEqual(row["send"]["stage"], "mail_from")
        self.assertEqual(row["inbound"]["port25"]["result"], "sent")
        self.assertEqual(len(report["candidates"]), 1)  # stops at the first that works

    def test_refused_values_are_skipped_with_the_server_reason(self):
        world = World(accepted=("Inherit", "Merge"), blocks={"Merge": {"emailSend"}})
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertEqual(report["pauseValue"]["@type"], "Merge")
        self.assertIn("invalidProperties", report["candidates"][0]["setError"])
        self.assertIn("unknown variant", report["candidates"][0]["setError"])

    def test_a_value_that_also_blocks_sign_in_is_not_chosen(self):
        world = World(accepted=("Inherit", "Custom", "Merge"),
                      blocks={"Custom": {"emailSend", "authenticate"}, "Merge": {"emailSend"}})
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertEqual(report["pauseValue"]["@type"], "Merge")
        self.assertFalse(report["candidates"][0]["stillReceives"])

    def test_a_value_that_changes_nothing_is_not_chosen(self):
        world = World(accepted=("Inherit", "Custom", "Merge", "Replace"), blocks={})
        code, report, _ = run_probe(world)
        self.assertEqual(code, 1)
        self.assertIsNone(report["pauseValue"])
        self.assertTrue(all(not row["sendingBlocked"] for row in report["candidates"]))
        self.assertEqual(report["candidates"][-1]["value"]["@type"], "Replace")
        self.assertNotIn("emailSend", report["candidates"][-1]["value"]["enabledPermissions"])
        self.assertEqual(report["leftBehind"], [])

    def test_mail_accepted_while_paused_is_not_a_pause(self):
        world = World()
        original = world.deliver

        def deliver(sender, recipient, message, authenticated):
            if authenticated and world.blocked(sender, "emailSend"):
                return  # accepted and silently held in the queue
            original(sender, recipient, message, authenticated)

        world.deliver = deliver
        code, report, _ = run_probe(world, ["--candidate", json.dumps(CUSTOM)])
        self.assertEqual(code, 1)
        row = report["candidates"][0]
        self.assertEqual(row["send"]["result"], "sent")
        self.assertTrue(row["acceptedButNotDelivered"])
        self.assertFalse(row["sendingBlocked"])

    def test_candidate_option_replaces_the_list(self):
        value = {"@type": "Merge", "disabledPermissions": {"emailSend": True}}
        world = World(accepted=("Inherit", "Merge"), blocks={"Merge": {"emailSend"}})
        code, report, _ = run_probe(world, ["--candidate", json.dumps(value)])
        self.assertEqual(code, 0)
        self.assertEqual([row["value"] for row in report["candidates"]], [value])

    def test_every_candidate_is_followed_by_inherit(self):
        world = World(accepted=("Inherit", "Custom", "Merge"),
                      blocks={"Custom": {"emailSend", "authenticate"}, "Merge": {"emailSend"}})
        run_probe(world)
        permissions = [patch["permissions"] for args in sets(world)
                       for patch in args.get("update", {}).values() if "permissions" in patch]
        accepted = [p for p in permissions if p["@type"] in world.accepted]
        self.assertEqual(accepted[1::2], [{"@type": "Inherit"}] * (len(accepted) // 2))


class SafetyTest(unittest.TestCase):
    def test_changes_and_deletes_only_its_own_accounts(self):
        world = World()
        before = copy.deepcopy(world.accounts["x1"])
        run_probe(world)
        ours = created_ids(world)
        self.assertEqual(len(ours), 2)
        for args in sets(world):
            self.assertLessEqual(set(args.get("update", {})), ours)
            self.assertLessEqual(set(args.get("destroy", [])), ours)
        self.assertEqual(world.accounts, {"x1": before})  # both probes deleted, nothing else touched

    def test_probe_accounts_are_made_under_the_test_domain(self):
        world = World()
        run_probe(world)
        made = [args["create"]["k1"] for args in sets(world) if "create" in args]
        self.assertEqual([m["name"] for m in made], [probe.PROBE, probe.PROBE2])
        self.assertEqual({m["domainId"] for m in made}, {"c"})

    def test_mail_goes_only_between_probe_addresses(self):
        world = World()
        run_probe(world)
        probes = {"%s@%s" % (n, DOMAIN) for n in (probe.PROBE, probe.PROBE2)}
        self.assertLessEqual(set(world.mailboxes), probes)

    def test_no_secret_reaches_the_report_or_stderr(self):
        world = World(accepted=("Inherit", "Custom", "Merge"),
                      blocks={"Custom": {"emailSend", "authenticate"}, "Merge": {"emailSend"}})
        world.echo_key_in_errors = True
        code, report, output = run_probe(world)
        passwords = generated_passwords(world)
        self.assertEqual(len(passwords), 2)
        self.assertIn("auth_failed", output)  # the echoing login error was recorded
        forbidden = [API_KEY, OTHER_SECRET, base64.b64encode(API_KEY.encode()).decode()]
        for password in passwords:
            forbidden.append(password)
            for user in ("guardprobe@" + DOMAIN, "guardprobe2@" + DOMAIN):
                forbidden.append(base64.b64encode(("\0%s\0%s" % (user, password)).encode()).decode())
        for secret in forbidden:
            self.assertNotIn(secret, output)
        self.assertNotIn("$hash", output)  # account objects are never reported whole

    def test_basic_auth_header_is_used_and_hidden(self):
        world = World()
        env = ["STALWART_URL=https://stalwart.invalid", "STALWART_API_KEY=" + API_KEY,
               "STALWART_AUTH=basic", "STALWART_API_USER=admin"]
        code, report, output = run_probe(world, run=container_runner(env))
        blob = base64.b64encode(("admin:" + API_KEY).encode()).decode()
        self.assertEqual(world.headers["Authorization"], "Basic " + blob)
        self.assertNotIn(blob, output)


class CleanupTest(unittest.TestCase):
    def test_interrupt_still_deletes_both_accounts(self):
        world = World()
        original = world.smtp
        connections = []

        def smtp(*args, **kwargs):  # Ctrl-C arrives while the second message is sent
            connections.append(args)
            if len(connections) == 2:
                raise KeyboardInterrupt
            return original(*args, **kwargs)

        world.smtp = smtp
        code, report, _ = run_probe(world)
        self.assertEqual(report["stopped"], "interrupted")
        self.assertEqual(code, 1)
        self.assertEqual(list(world.accounts), ["x1"])
        self.assertEqual(report["leftBehind"], [])

    def test_unexpected_error_still_deletes_both_accounts(self):
        world = World()
        original = world.imap

        def imap(*args):
            raise RuntimeError("boom")

        world.imap = imap
        code, report, _ = run_probe(world)
        self.assertEqual(list(world.accounts), ["x1"])
        self.assertIn(code, (1,))
        world.imap = original

    def test_failed_delete_is_left_behind_with_exit_3(self):
        world = World()
        world.refuse_destroy = True
        code, report, output = run_probe(world)
        self.assertEqual(code, 3)
        self.assertEqual({item["address"] for item in report["leftBehind"]},
                         {"%s@%s" % (n, DOMAIN) for n in (probe.PROBE, probe.PROBE2)})
        self.assertIn("LEFT BEHIND", output)

    def test_a_create_without_an_answer_is_checked_by_address(self):
        world = World()
        original = world.http
        state = {"n": 0}

        def http(url, headers, body):
            method, args, _ = body["methodCalls"][0]
            if method == "x:Account/set" and "create" in args and state["n"] == 0:
                state["n"] = 1
                original(url, headers, body)  # the server makes it, the answer is lost
                raise TimeoutError("read timed out")
            return original(url, headers, body)

        world.http = http
        code, report, _ = run_probe(world)
        self.assertEqual(code, 3)
        self.assertEqual([item["address"] for item in report["leftBehind"]],
                         ["%s@%s" % (probe.PROBE, DOMAIN)])

    def test_signal_during_a_create_waits_for_the_id(self):
        interrupts = probe.Interrupts(lambda text: None)
        with self.assertRaises(KeyboardInterrupt):
            with interrupts.held():
                interrupts.handle(15, None)  # delayed, not raised here
                noted = True
        self.assertTrue(noted)
        self.assertTrue(interrupts.shielded)
        interrupts.handle(15, None)  # during cleanup: ignored


class CapTest(unittest.TestCase):
    def test_cap_stored_and_enforced(self):
        code, report, _ = run_probe(World())
        cap = report["cap"]
        self.assertEqual((cap["stored"], cap["enforced"], cap["fourth"]), (True, True, "refused"))
        self.assertEqual([m["result"] for m in cap["messages"]], ["sent"] * 3 + ["refused"])
        self.assertEqual((cap["sender"], cap["priorSends"]), ("guardprobe2@" + DOMAIN, 0))

    def test_cap_counts_earlier_sends_of_the_cap_account(self):
        world = World()
        world.smtp_port25_refused = True  # inbound falls back to guardprobe2's submission
        code, report, _ = run_probe(world)
        cap = report["cap"]
        self.assertEqual(cap["priorSends"], 1)
        self.assertEqual(cap["outcomes"], ["delivered", "delivered", "refused", "refused"])
        self.assertTrue(cap["enforced"])

    def test_cap_on_the_pause_account_is_never_set(self):
        world = World()
        run_probe(world)
        targets = [ident for args in sets(world) for ident, patch in args.get("update", {}).items()
                   if "outboundRateLimit" in patch]
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets, ["p2"])  # guardprobe2, made second

    def test_cap_stored_but_ignored(self):
        code, report, _ = run_probe(World(rate_limit="ignored"))
        self.assertEqual((report["cap"]["stored"], report["cap"]["enforced"]), (True, False))

    def test_cap_property_refused(self):
        code, report, _ = run_probe(World(rate_limit="refused"))
        self.assertFalse(report["cap"]["stored"])
        self.assertIn("invalidProperties", report["cap"]["setError"])


class OwnershipTest(unittest.TestCase):
    """Review round 1, item 1: never delete an account that is not the probe's."""

    def test_created_id_with_another_address_is_not_destroyed(self):
        world = World()
        world.create_id_override = {probe.PROBE: "x1"}  # the server answers with someone else's id
        code, report, output = run_probe(world)
        self.assertIn("x1", world.accounts)
        self.assertEqual(code, 3)
        left = [item for item in report["leftBehind"] if item["id"] == "x1"]
        self.assertEqual(len(left), 1)
        self.assertIn("check by hand", left[0]["reason"])
        self.assertNotIn("customer@client.invalid", output)  # the other account is not named
        destroyed = [i for args in sets(world) for i in args.get("destroy", [])]
        self.assertNotIn("x1", destroyed)

    def test_destroy_reads_the_address_first(self):
        world = World()
        vault = probe.Vault()
        config = probe.make_config({"STALWART_URL": "https://stalwart.invalid",
                                    "STALWART_API_KEY": API_KEY})
        mail = probe.Mail("mail.invalid", world.smtp, world.imap, vault, world.clock, world.clock.sleep)
        run = probe.Probe(probe.Api(config, world.http, vault), mail, vault,
                          probe.Interrupts(lambda text: None), lambda text: None)
        run.ids = {probe.PROBE: "x1", probe.PROBE2: "gone"}
        run.cleanup()
        self.assertIn("x1", world.accounts)
        self.assertEqual([item["id"] for item in run.report["leftBehind"]], ["x1"])
        destroyed = [i for args in sets(world) for i in args.get("destroy", [])]
        self.assertEqual(destroyed, [])  # "gone" was already absent: nothing to delete


class AuthFailureCapTest(unittest.TestCase):
    """Item 3: at most three failed logins in one run."""

    def test_stops_after_three_failed_logins_and_cleans_up(self):
        both = {"emailSend", "authenticate"}
        world = World(accepted=("Inherit", "Custom", "Merge", "Replace"),
                      blocks={"Custom": both, "Merge": both, "Replace": both})
        code, report, _ = run_probe(world)
        self.assertEqual(world.login_failures, 3)
        self.assertIn("failed logins", report["stopped"])
        self.assertEqual(list(world.accounts), ["x1"])
        self.assertEqual(code, 1)
        self.assertEqual(report["authFailures"], 3)


class BlockedAtTest(unittest.TestCase):
    """Item 4: report where sending was refused; prefer a refusal after sign-in."""

    def test_prefers_a_refusal_at_mail_from_over_one_at_login(self):
        world = World(accepted=("Inherit", "Custom", "Merge"),
                      blocks={"Custom": {"smtpLogin"}, "Merge": {"emailSend"}})
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertEqual(report["pauseValue"]["@type"], "Merge")
        self.assertEqual(report["blockedAt"], {"stage": "mail_from", "code": 550})

    def test_a_login_refusal_is_used_when_nothing_better_works(self):
        world = World(accepted=("Inherit", "Custom"), blocks={"Custom": {"smtpLogin"}})
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertEqual(report["pauseValue"], CUSTOM)
        self.assertEqual(report["blockedAt"], {"stage": "login", "code": 535})

    def test_no_pause_value_means_no_blocked_at(self):
        code, report, _ = run_probe(World(accepted=("Inherit",)))
        self.assertIsNone(report["pauseValue"])
        self.assertIsNone(report["blockedAt"])


class CapResultTest(unittest.TestCase):
    """Item 5: stored means read back as {perHour: 3}; held mail is re-checked."""

    def test_a_dropped_cap_is_not_stored_and_not_judged(self):
        world = World(rate_limit="dropped")
        code, report, _ = run_probe(world)
        cap = report["cap"]
        self.assertFalse(cap["stored"])
        self.assertIsNone(cap["enforced"])
        self.assertEqual(cap["messages"], [])
        self.assertTrue(any("not stored" in note for note in report["notes"]))

    def test_a_different_read_back_is_not_stored(self):
        world = World()
        original = world.account_get

        def account_get(args):
            result = original(args)
            for item in result["list"]:
                if "outboundRateLimit" in item:
                    item["outboundRateLimit"] = {"perHour": 30}
            return result

        world.account_get = account_get
        code, report, _ = run_probe(world)
        self.assertFalse(report["cap"]["stored"])
        self.assertIsNone(report["cap"]["enforced"])

    def test_late_delivery_is_not_enforcement(self):
        code, report, _ = run_probe(World(rate_limit="delayed"))
        cap = report["cap"]
        self.assertEqual(cap["fourth"], "delivered")
        self.assertFalse(cap["enforced"])

    def test_mail_still_held_after_the_recheck_counts_as_enforced(self):
        code, report, _ = run_probe(World(rate_limit="held"))
        cap = report["cap"]
        self.assertEqual(cap["fourth"], "held")
        self.assertTrue(cap["enforced"])
        self.assertGreaterEqual(cap["recheckSeconds"], 120)


class AliasShapeTest(unittest.TestCase):
    """Item 6: learn the live aliases shape (ruling R14)."""

    def test_alias_is_added_to_guardprobe_and_its_shape_reported(self):
        world = World()
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertEqual(report["aliasShape"],
                         {"0": {"name": probe.ALIAS, "domainId": "c"}})
        alias_patches = [(ident, patch) for args in sets(world)
                         for ident, patch in args.get("update", {}).items() if "aliases" in patch]
        self.assertEqual({ident for ident, _ in alias_patches}, {"p1"})  # guardprobe only

    def test_rejected_alias_shapes_are_reported_and_the_run_goes_on(self):
        world = World(alias_mode="reject")
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertIsNone(report["aliasShape"])
        self.assertTrue(all(a["error"] for a in report["aliasAttempts"]))
        self.assertGreaterEqual(len(report["aliasAttempts"]), 2)
        self.assertTrue(any("alias" in note for note in report["notes"]))

    def test_refuses_when_the_alias_address_exists_anywhere(self):
        for where in ("address", "alias"):
            world = World()
            if where == "address":
                world.accounts["y1"] = {"id": "y1", "name": probe.ALIAS, "domainId": "c",
                                        "emailAddress": "%s@%s" % (probe.ALIAS, DOMAIN),
                                        "aliases": {}}
            else:
                world.accounts["x1"]["aliases"] = {"0": {"name": probe.ALIAS, "domainId": "c"}}
            code, report, _ = run_probe(world)
            self.assertEqual(code, 2, where)
            self.assertEqual(sets(world), [])


class FallbackKeptTest(unittest.TestCase):
    """Review round 2: the failed-login cap must not throw away a value already found."""

    def test_three_values_all_refused_at_login_keep_the_first(self):
        world = World(accepted=("Inherit", "Custom", "Merge", "Replace"),
                      blocks={"Custom": {"smtpLogin"}, "Merge": {"smtpLogin"},
                              "Replace": {"smtpLogin"}})
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0)
        self.assertEqual(report["pauseValue"], CUSTOM)
        self.assertEqual(report["blockedAt"], {"stage": "login", "code": 535})
        self.assertLessEqual(world.login_failures, probe.MAX_AUTH_FAILURES)
        self.assertIsNone(report["stopped"])
        self.assertTrue(report["cap"]["stored"])  # the cap test still ran
        self.assertTrue(report["cap"]["enforced"])
        self.assertEqual(list(world.accounts), ["x1"])

    def test_limit_hit_after_a_fallback_still_reports_it(self):
        world = World(accepted=("Inherit", "Custom", "Merge"),
                      blocks={"Custom": {"smtpLogin"}, "Merge": {"emailSend", "authenticate"}})
        code, report, _ = run_probe(world)
        self.assertEqual(world.login_failures, 3)
        self.assertIn("failed logins", report["stopped"])
        self.assertEqual(report["pauseValue"], CUSTOM)
        self.assertEqual(report["blockedAt"], {"stage": "login", "code": 535})
        self.assertEqual(report["cap"]["messages"], [])  # no more logins after the limit
        self.assertEqual(code, 0)
        self.assertEqual(list(world.accounts), ["x1"])


class CreateShapeTest(unittest.TestCase):
    """Live run 2026-11-26: a create without a top-level "@type" is refused."""

    def test_accounts_are_created_with_a_top_level_user_type(self):
        world = World()
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0, report["notes"])
        made = [args["create"]["k1"] for args in sets(world) if "create" in args]
        self.assertEqual([m.get("@type") for m in made], ["User", "User"])

    def test_refused_quotas_fall_back_to_a_create_without_them(self):
        world = World(refuse_quotas=True)
        code, report, _ = run_probe(world)
        self.assertEqual(code, 0, report["notes"])
        attempts = report["createAttempts"][probe.PROBE]
        self.assertIn("Invalid quota type", attempts[0]["error"])
        self.assertIsNone(attempts[-1]["error"])
        self.assertNotIn("quotas", world.accounts.get("p1", {}))

    def test_every_create_error_is_in_the_note(self):
        world = World(refuse_create=True)
        code, report, _ = run_probe(world)
        self.assertEqual(code, 1)
        note = next(n for n in report["notes"] if n.startswith("could not create"))
        attempts = report["createAttempts"][probe.PROBE]
        self.assertGreaterEqual(len(attempts), 3)
        for attempt in attempts:
            self.assertIn(attempt["shape"], note)
            self.assertIn(attempt["error"], note)
        self.assertEqual(len({a["error"] for a in attempts}), len(attempts))  # distinct texts
        self.assertNotIn(API_KEY, json.dumps(report))
        for secret in generated_passwords(world):
            self.assertNotIn(secret, json.dumps(report))

    def test_alias_set_of_addresses_shape(self):
        world = World(alias_mode="set")
        code, report, _ = run_probe(world)
        self.assertEqual(report["aliasShape"], {"%s@%s" % (probe.ALIAS, DOMAIN): True})


class ConfigTest(unittest.TestCase):
    def test_credentials_come_from_the_platform_container(self):
        world = World()
        run = container_runner()
        code, report, output = run_probe(world, run=run)
        self.assertEqual(code, 0)
        self.assertEqual(run.commands[1], ["docker", "exec",
                                           probe.PLATFORM_CONTAINER_PREFIX + "-20261124T204334",
                                           "printenv"])
        self.assertEqual(world.headers["Authorization"], "Bearer " + API_KEY)
        self.assertNotIn(OTHER_SECRET, output)
        self.assertNotIn(API_KEY, output)

    def test_missing_key_names_the_key_only(self):
        world = World()
        code, report, output = run_probe(
            world, run=container_runner(["STALWART_URL=https://stalwart.invalid",
                                         "SMTP_PASS=" + OTHER_SECRET]))
        self.assertEqual(code, 2)
        self.assertIn("STALWART_API_KEY", output)
        self.assertNotIn(OTHER_SECRET, output)
        self.assertEqual(world.calls, [])

    def test_env_file(self):
        import tempfile, os
        world = World()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "probe.env")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("# c\nexport STALWART_URL='https://stalwart.invalid/'\n"
                             "STALWART_API_KEY=%s\n" % API_KEY)
            run = container_runner()
            code, report, _ = run_probe(world, ["--env-file", path], run=run)
        self.assertEqual(code, 0)
        self.assertEqual(run.commands, [])  # docker is not touched

    def test_mail_host_defaults_to_the_url_host(self):
        config = probe.make_config({"STALWART_URL": "https://stalwart.invalid/",
                                    "STALWART_API_KEY": API_KEY})
        self.assertEqual(config.mail_host, "stalwart.invalid")
        self.assertNotIn(API_KEY, repr(config))

    def test_bad_candidate_json_exits_2(self):
        code, report, output = run_probe(World(), ["--candidate", "not json"])
        self.assertEqual(code, 2)

    def test_container_must_be_unique(self):
        def run(argv):
            return "a\nb\n" if argv[:2] == ["docker", "ps"] else None
        code, report, output = run_probe(World(), run=run)
        self.assertEqual(code, 2)
        self.assertIn("expected one running container", output)


if __name__ == "__main__":
    unittest.main()
