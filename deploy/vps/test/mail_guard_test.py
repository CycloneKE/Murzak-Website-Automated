"""Tests for deploy/vps/bin/murzak-mail-guard.

No network. Run with
    python deploy/vps/test/mail_guard_test.py -v

fixtures/mail_guard/stalwart.log holds lines captured from the live Stalwart
v0.16.27 log, with every email address replaced by a *.invalid one.
"""
import base64
import contextlib
import copy
import functools
import importlib.machinery
import importlib.util
import inspect
import io
import json
import os
import pathlib
import smtplib
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import traceback
import unittest
import unittest.mock
import urllib.error
from datetime import datetime, timedelta, timezone

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "mail_guard" / "stalwart.log"

sys.dont_write_bytecode = True  # keep __pycache__ out of deploy/vps/bin
loader = importlib.machinery.SourceFileLoader("mail_guard", str(BIN / "murzak-mail-guard"))
spec = importlib.util.spec_from_loader("mail_guard", loader)
guard = importlib.util.module_from_spec(spec)
sys.modules["mail_guard"] = guard
loader.exec_module(guard)

LINES = FIXTURE.read_text(encoding="utf-8").splitlines()

REJECTED_QID = "338027872367150080"  # Gmail 550 5.7.26, 2026-10-31
FIVE_QID = "338163476419580416"  # one message to five recipients
SUBMITTED_QID = "342532858098766848"  # authenticated, delivered, 2026-11-25

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
GMAIL = "gmail-smtp-in.l.google.com"

# SYNTHETIC: the captured log holds no delivery.dsn-temp-fail line. This one is
# modelled on the real delivery.dsn-perm-fail line.
SYNTHETIC_TEMP_FAIL = (
    '2026-11-25T13:20:00Z INFO DSN temporary failure notification (delivery.dsn-temp-fail) '
    'queueId = 900, queueName = "remote", from = "sender1@platform.invalid", '
    'to = ["user1@freemail.invalid", "user2@freemail.invalid"], size = 100, total = 2, '
    'to = "user2@freemail.invalid", hostname = "gmail-smtp-in.l.google.com", '
    'details = "Unexpected response for RCPT TO: Code: 421, Enhanced code: 4.7.0, '
    'Message: Try again later", total = 0'
)


def find_lines(event_id, queue_id=None):
    found = [
        line for line in LINES
        if "(%s)" % event_id in line and (queue_id is None or "queueId = %s," % queue_id in line)
    ]
    if not found:
        raise AssertionError("no fixture line for %s %s" % (event_id, queue_id))
    return found


def find_line(event_id, queue_id=None):
    return find_lines(event_id, queue_id)[0]


def parse_all(lines):
    return [event for event in map(guard.parse_line, lines) if event is not None]


def stamp(ts):
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def queued(qid, sender, recipients, ts=NOW):
    to = ", ".join('"%s"' % r for r in recipients)
    return (
        "%s INFO Queued message submission for delivery (queue.authenticated-message-queued) "
        'queueId = %s, from = "%s", to = [%s], size = 100' % (stamp(ts), qid, sender, to)
    )


def outcome(event_id, qid, sender, recipient, ts=NOW, code=None, details="OK",
            queue="remote", hostname=GMAIL):
    code_pair = "" if code is None else "code = %d, " % code
    return (
        '%s INFO Outcome (%s) queueId = %s, queueName = "%s", from = "%s", to = ["%s"], '
        'size = 100, total = 1, hostname = "%s", to = "%s", %sdetails = "%s", elapsed = 5ms'
        % (stamp(ts), event_id, qid, queue, sender, recipient, hostname, recipient,
           code_pair, details)
    )


def counted(*lines):
    counters = {}
    guard.add_events(counters, parse_all(lines))
    return counters


def senders(counters):
    return sorted(key for key in counters if key != "_auth_queue_ids")


class ParseLineTest(unittest.TestCase):
    def check(self, line, **expected):
        event = guard.parse_line(line)
        self.assertIsNotNone(event, line)
        for name, value in expected.items():
            self.assertEqual(getattr(event, name), value, name)
        return event

    def test_patterns_table(self):
        self.assertEqual(guard.PATTERNS, {
            "queue.authenticated-message-queued": "auth_queued",
            "delivery.delivered": "delivered",
            "delivery.message-rejected": "perm_fail",
            "delivery.dsn-perm-fail": "perm_fail",
            "delivery.dsn-temp-fail": "temp_fail",
        })

    def test_parses_each_event_kind(self):
        self.check(
            find_line("queue.authenticated-message-queued", SUBMITTED_QID),
            ts=datetime(2026, 11, 25, 13, 13, 14, tzinfo=timezone.utc),
            kind="auth_queued", queue_id=SUBMITTED_QID, queue_name=None,
            sender="sender1@platform.invalid", recipients=["user9@freemail.invalid"],
            code=None, details="",
        )
        self.check(
            find_line("delivery.delivered", SUBMITTED_QID),
            kind="delivered", queue_id=SUBMITTED_QID, queue_name="remote",
            sender="sender1@platform.invalid", recipients=["user9@freemail.invalid"],
            code=250, hostname=GMAIL,
        )
        rejected = self.check(
            find_line("delivery.message-rejected", REJECTED_QID),
            kind="perm_fail", queue_id=REJECTED_QID, queue_name="remote",
            sender="sender1@platform.invalid", recipients=["user1@freemail.invalid"],
            code=550, hostname=GMAIL,
        )
        self.assertTrue(rejected.details.startswith("Your email has been blocked"))
        self.assertIn("unauthenticated.\nGmail requires", rejected.details)
        self.assertTrue(rejected.details.endswith("- gsmtp"))
        dsn = self.check(
            find_line("delivery.dsn-perm-fail", REJECTED_QID),
            kind="perm_fail", queue_id=REJECTED_QID, queue_name="remote",
            sender="sender1@platform.invalid", recipients=["user1@freemail.invalid"],
            code=550, hostname=GMAIL,
        )
        self.assertIn("Enhanced code: 5.7.26", dsn.details)
        self.check(
            SYNTHETIC_TEMP_FAIL,
            kind="temp_fail", queue_id="900", queue_name="remote",
            sender="sender1@platform.invalid", recipients=["user2@freemail.invalid"],
            code=421,
        )

    def test_scalar_to_is_the_recipient_of_the_line(self):
        events = parse_all(find_lines("delivery.delivered", FIVE_QID))
        self.assertEqual(
            [e.recipients for e in events],
            [["user%d@freemail.invalid" % n] for n in range(2, 7)],
        )

    def test_envelope_list_is_used_without_a_scalar_to(self):
        event = guard.parse_line(find_line("queue.authenticated-message-queued", FIVE_QID))
        self.assertEqual(event.recipients, ["user%d@freemail.invalid" % n for n in range(2, 7)])

    def test_rejection_kind_follows_the_code(self):
        line = find_line("delivery.message-rejected", REJECTED_QID)
        self.check(line.replace("code = 550", "code = 421"), kind="temp_fail", code=421)
        self.check(line.replace("code = 550", "code = 554"), kind="perm_fail", code=554)

    def test_dsn_perm_fail_with_4xx_code_stays_permanent(self):
        line = find_line("delivery.dsn-perm-fail", REJECTED_QID).replace("Code: 550", "Code: 421")
        self.check(line, kind="perm_fail", code=421)

    def test_dsn_without_a_code_anywhere(self):
        line = outcome("delivery.dsn-perm-fail", 1, "a@x.invalid", "b@y.invalid",
                       details="Connection timed out")
        self.check(line, kind="perm_fail", code=None)

    def test_crlf_is_stripped(self):
        line = find_line("delivery.delivered", SUBMITTED_QID)
        self.assertEqual(guard.parse_line(line + "\r\n"), guard.parse_line(line))

    def test_unknown_line_returns_none(self):
        for event_id in ("auth.success", "smtp.ehlo", "queue.report-queued",
                         "queue.message-queued", "queue.dsn-queued", "delivery.dsn-success",
                         "message-ingest.ham", "server.startup"):
            self.assertIsNone(guard.parse_line(find_line(event_id)), event_id)

    def test_arbitrary_lines_never_raise(self):
        head = " INFO Message delivered (delivery.delivered) "
        good = 'queueId = 1, from = "a@x", to = "b@y"'
        junk = [
            "", "\n", "garbage", "(delivery.delivered)", "\x00\x1b[31m�",
            "2026-13-45T99:99:99Z" + head + good,
            "0001-01-01T00:00:00+23:59" + head + good,
            "2026-11-25T00:00:00Z" + head,
            "2026-11-25T00:00:00Z" + head + 'queueId = x, from = "a@x", to = "b@y"',
            "2026-11-25T00:00:00Z" + head + 'queueId = 1, from = ["a@x"], to = "b@y"',
            "2026-11-25T00:00:00Z" + head + 'queueId = 1, from = "a@x", to = []',
            "2026-11-25T00:00:00Z" + head + 'queueId = 1, from = "' + "\\" * 5001,
            "2026-11-25T00:00:00Z" + head + "to = [" + '"a", ' * 5000,
        ]
        for line in junk:
            self.assertIsNone(guard.parse_line(line), line[:80])
        for line in LINES + [SYNTHETIC_TEMP_FAIL]:
            for end in range(len(line)):
                guard.parse_line(line[:end])

    def test_non_ascii_digits_in_code_are_ignored(self):
        line = outcome("delivery.delivered", 1, "a@x.invalid", "b@y.invalid", code=250)
        self.check(line.replace("code = 250", "code = ²²²"), code=None)

    def test_event_id_inside_a_value_is_not_the_event(self):
        line = (
            "2026-11-25T00:00:00Z INFO SMTP MAIL FROM command (smtp.mail-from) "
            'from = "(delivery.delivered) queueId = 1, from = a@x, to = b@y"'
        )
        self.assertIsNone(guard.parse_line(line))

    def test_pairs_inside_details_do_not_override_fields(self):
        hostile = r"550 no, queueId = 999, from = \"victim@x.invalid\", code = 250"
        line = outcome("delivery.message-rejected", 1, "a@x.invalid", "b@y.invalid",
                       code=550, details=hostile)
        self.check(line, queue_id="1", sender="a@x.invalid",
                   recipients=["b@y.invalid"], code=550)

    def test_unescaped_quote_in_details_is_kept(self):
        line = outcome("delivery.message-rejected", 1, "a@x.invalid", "b@y.invalid",
                       code=550, details='user "bob", is blocked')
        self.check(line, details='user "bob", is blocked')


class PolicyBlockTest(unittest.TestCase):
    def test_policy_block_detection(self):
        self.assertTrue(guard.is_policy_block(550, "x 5.7.26 sender is unauthenticated"))
        self.assertTrue(guard.is_policy_block(421, "4.7.0 your IP has been blocked"))
        self.assertFalse(guard.is_policy_block(550, "5.1.1 user unknown"))
        self.assertFalse(guard.is_policy_block(250, "OK"))

    def test_no_code_or_success_code_is_never_a_block(self):
        self.assertFalse(guard.is_policy_block(None, "blocked as spam"))
        self.assertFalse(guard.is_policy_block(250, "OK, not blocked"))

    def test_greylisting_is_not_a_block(self):
        self.assertFalse(guard.is_policy_block(451, "4.7.1 Greylisted, try later", GMAIL))
        self.assertFalse(guard.is_policy_block(451, "Graylisting in action, spam check", GMAIL))

    def test_words_match_in_any_case(self):
        for text in ("BLOCKED", "looks like Spam", "Unauthenticated mail"):
            self.assertTrue(guard.is_policy_block(550, text), text)

    def test_enhanced_code_5_7(self):
        self.assertTrue(guard.is_policy_block(550, "5.7.1 not permitted"))
        self.assertTrue(guard.is_policy_block(550, "Code: 550, Enhanced code: 5.7.26, Message: no"))
        self.assertTrue(guard.is_policy_block(554, "rejected (5.7.1)."))

    def test_enhanced_code_4_7_needs_a_large_provider(self):
        text = "4.7.0 try again later"
        for host in (GMAIL, "SMTP.GOOGLE.COM.", "aspmx2.googlemail.com",
                     "contoso-com.mail.protection.outlook.com",
                     "outlook-com.olc.protection.outlook.com", "contoso-com.o-v1.mx.microsoft",
                     "mta5.am0.yahoodns.net"):
            self.assertTrue(guard.is_policy_block(421, text, host), host)
        for host in ("", "mx.example.invalid", "evilgoogle.com", "google.com.example.invalid"):
            self.assertFalse(guard.is_policy_block(421, text, host), host)

    def test_words_inside_email_addresses_do_not_count(self):
        for text in ("5.1.1 <spam@x.invalid> user unknown",
                     "5.1.1 user blocked@y.invalid does not exist",
                     "no mailbox bob@spam-blocked.invalid here",
                     "unknown recipient (unauthenticated.user@y.invalid).",
                     "unknown:'antispam+bob@y.invalid'"):
            self.assertFalse(guard.is_policy_block(550, text), text)

    def test_words_next_to_email_addresses_still_count(self):
        for text in ("<a@x.invalid> rejected as spam",
                     "blocked:<a@x.invalid>",
                     "spam@x.invalid: sender is unauthenticated",
                     "5.7.1 <spam@x.invalid> not permitted"):
            self.assertTrue(guard.is_policy_block(550, text), text)

    def assert_not_blocks(self, *texts, code=550):
        for text in texts:
            self.assertFalse(guard.is_policy_block(code, text, GMAIL), text)

    def assert_blocks(self, *texts, code=550):
        for text in texts:
            self.assertTrue(guard.is_policy_block(code, text, GMAIL), text)

    def test_bad_address_bounce_with_a_filter_url_does_not_count(self):
        self.assert_not_blocks(
            "550 5.1.1 user unknown; see https://antispam.example.invalid/help",
            "5.2.2 mailbox full, blocked.example.invalid",
        )

    def test_words_inside_urls_and_hostnames_do_not_count(self):
        self.assert_not_blocks(
            "user unknown, see https://antispam.example.invalid/help",
            "user unknown (http://192.0.2.1/spam/blocked)",
            "no such user at mx.antispam.example.invalid.",
            "no such user, see example.invalid/blocked-senders?why=spam",
            "relayed by [unauthenticated.example.invalid] user unknown",
            "listed on 78.217.124.187.spam.example.invalid user unknown",
        )

    def test_keyword_alone_does_not_override_an_address_or_mailbox_status(self):
        self.assert_not_blocks(
            "5.1.1 recipient blocked",
            "550-5.1.1 no such user. Spam is not accepted.",
            "5.2.1 mailbox disabled for spam",
            "Code: 550, Enhanced code: 5.1.1, Message: unauthenticated user unknown",
            "5.1.1.User unknown, not spam",
        )
        self.assert_not_blocks("4.2.2 over quota, spam folder full", code=452)

    def test_a_policy_status_still_counts_beside_an_address_status(self):
        self.assert_blocks("5.1.0 sender refused; 5.7.1 blocked")

    def test_plain_policy_wording_counts(self):
        self.assert_blocks(
            "rejected as spam",
            "This message is spam.",
            "Sender blocked...try later",
            "blocked, see https://help.example.invalid/why",
            "rejected as spam by mx.example.invalid",
            "blocked using zen.example.invalid",
        )

    def test_real_gmail_rejection_counts(self):
        for event_id in ("delivery.message-rejected", "delivery.dsn-perm-fail"):
            event = guard.parse_line(find_line(event_id, REJECTED_QID))
            self.assertIn("has been blocked", event.details)
            self.assertIn("unauthenticated", event.details)
            self.assert_blocks(event.details)

    def test_stripping_names_keeps_status_codes(self):
        self.assert_blocks(
            "5.7.26 not accepted",
            "refused [5.7.26].",
            "5.7.1.Message refused",
            "refused 5.7.1, see https://help.example.invalid/why",
            "5.7.1 refused by mx.example.invalid",
        )

    def test_a_status_code_inside_a_url_does_not_count(self):
        self.assert_not_blocks("refused, see https://help.example.invalid/codes/5.7.1")

    def test_greylist_veto_ignores_names(self):
        self.assert_blocks(
            "4.7.1 blocked, see https://greylist.example.invalid/help",
            "4.7.1 <greylist@x.invalid> deferred",
            code=421,
        )
        self.assert_blocks("spam refused by graylist.example.invalid")

    def test_ip_addresses_are_not_enhanced_codes(self):
        self.assertFalse(guard.is_policy_block(550, "no route to 10.5.7.2"))
        self.assertFalse(guard.is_policy_block(550, "host 5.7.12.9 refused"))
        self.assertFalse(guard.is_policy_block(421, "peer 192.4.7.1 busy", GMAIL))


class CountersTest(unittest.TestCase):
    def test_policy_domains_are_the_domains_of_blocked_recipients(self):  # F6a
        lines = []
        for qid, recipient in ((1, "a@one.invalid"), (2, "b@one.invalid"), (3, "c@ONE.invalid")):
            lines += [queued(qid, "s@x.invalid", [recipient]),
                      outcome("delivery.message-rejected", qid, "s@x.invalid", recipient,
                              code=550, details="rejected as spam")]
        lines += [queued(4, "s@x.invalid", ["d@two.invalid"]),
                  outcome("delivery.delivered", 4, "s@x.invalid", "d@two.invalid")]
        stats = guard.sender_stats(counted(*lines), "s@x.invalid", NOW)
        self.assertEqual((stats.policy_blocks, stats.policy_domains), (3, 1))
        lines += [queued(5, "s@x.invalid", ["e@two.invalid"]),
                  outcome("delivery.message-rejected", 5, "s@x.invalid", "e@two.invalid",
                          code=550, details="rejected as spam")]
        stats = guard.sender_stats(counted(*lines), "s@x.invalid", NOW)
        self.assertEqual((stats.policy_blocks, stats.policy_domains), (4, 2))

    def test_messages_queued_up_to_an_unpause_never_count(self):  # F1
        unpaused = NOW
        old, new = NOW - timedelta(minutes=10), NOW + timedelta(minutes=1)
        lines = [queued(1, "a@x.invalid", ["r1@y.invalid", "r2@z.invalid"], old),
                 queued(2, "a@x.invalid", ["r3@y.invalid"], unpaused),  # at: old too
                 queued(3, "a@x.invalid", ["r4@y.invalid"], new)]
        # Later outcomes of the old messages (a deferred queue retries for days).
        for qid, recipient in ((1, "r1@y.invalid"), (1, "r2@z.invalid"), (2, "r3@y.invalid")):
            lines.append(outcome("delivery.message-rejected", qid, "a@x.invalid", recipient,
                                 new, code=550, details="rejected as spam"))
        lines.append(outcome("delivery.delivered", 3, "a@x.invalid", "r4@y.invalid", new))
        counters = counted(*lines)
        later = NOW + timedelta(minutes=5)
        everything = guard.sender_stats(counters, "a@x.invalid", later)
        self.assertEqual((everything.recipients, everything.perm_fail, everything.policy_blocks),
                         (4, 3, 2))
        stats = guard.sender_stats(counters, "a@x.invalid", later, unpaused_at=unpaused)
        self.assertEqual(stats, guard.Stats(attempts=1, delivered=1, perm_fail=0,
                                            policy_blocks=0, recipients=1))

    def test_outcome_of_an_unknown_queue_time_does_not_count_after_an_unpause(self):  # F1
        counters = counted(
            queued(1, "a@x.invalid", ["r1@y.invalid"], NOW + timedelta(minutes=1)),
            outcome("delivery.dsn-perm-fail", 1, "a@x.invalid", "r1@y.invalid",
                    NOW + timedelta(minutes=2), code=550, details="Code: 550 user unknown"))
        del counters["_auth_queue_ids"]["1"]  # its queue time is gone
        stats = guard.sender_stats(counters, "a@x.invalid", NOW + timedelta(minutes=5),
                                   unpaused_at=NOW)
        self.assertEqual((stats.recipients, stats.perm_fail), (1, 0))

    def test_only_authenticated_remote_counted(self):
        report = [x for x in LINES
                  if 'queueName = "report"' in x or "(queue.report-queued)" in x]
        local = [x for x in LINES if 'queueName = "local"' in x]
        inbound = [x for x in LINES if 'listenerId = "smtp"' in x]
        self.assertTrue(parse_all(report), "fixture needs a parsable report line")
        self.assertTrue(local and inbound)
        self.assertEqual(senders(counted(*(report + local + inbound))), [])

    def test_whole_fixture_counts_only_submitters(self):
        self.assertEqual(
            senders(counted(*LINES)),
            ["sender1@platform.invalid", "sender2@platform.invalid"],
        )

    def test_remote_outcome_without_submission_is_ignored(self):
        counters = counted(outcome("delivery.delivered", 5, "a@x.invalid", "b@y.invalid"))
        self.assertEqual(senders(counters), [])

    def test_local_outcome_of_an_authenticated_message_is_ignored(self):
        counters = counted(
            queued(5, "a@x.invalid", ["b@x.invalid"]),
            outcome("delivery.delivered", 5, "a@x.invalid", "b@x.invalid", queue="local"),
        )
        stats = guard.sender_stats(counters, "a@x.invalid", NOW)
        self.assertEqual((stats.attempts, stats.delivered), (0, 0))

    def test_multi_recipient_counts_each_recipient(self):
        recipients = ["r%d@y.invalid" % n for n in range(50)]
        counters = counted(queued(7, "a@x.invalid", recipients))
        self.assertEqual(guard.sender_stats(counters, "a@x.invalid", NOW).recipients, 50)

    def test_recipients_on_the_senders_own_domain_are_not_external(self):
        counters = counted(queued(7, "a@x.invalid", ["b@X.invalid", "c@y.invalid",
                                                     "d@sub.x.invalid"]))
        self.assertEqual(guard.sender_stats(counters, "a@x.invalid", NOW).recipients, 2)

    def test_sender_normalised_lowercase(self):
        counters = counted(
            queued(8, "Sales@Client.INVALID", ["B@Y.invalid"]),
            outcome("delivery.delivered", 8, "sales@client.invalid", "b@y.invalid"),
            queued(9, "sales@client.invalid", ["c@y.invalid"]),
        )
        self.assertEqual(senders(counters), ["sales@client.invalid"])
        stats = guard.sender_stats(counters, "SALES@client.invalid", NOW)
        self.assertEqual((stats.recipients, stats.delivered), (2, 1))
        event = guard.parse_line(queued(8, "Sales@Client.INVALID", ["B@Y.invalid"]))
        self.assertEqual((event.sender, event.recipients),
                         ("sales@client.invalid", ["b@y.invalid"]))

    def test_sender_without_an_address_is_ignored(self):
        counters = counted(queued(8, "<>", ["b@y.invalid"]),
                           queued(9, "_auth_queue_ids", ["b@y.invalid"]))
        self.assertEqual(counters, {"_auth_queue_ids": {}})

    def test_adding_the_same_events_twice_changes_nothing(self):
        events = parse_all(LINES + [queued(900, "sender1@platform.invalid",
                                           ["user2@freemail.invalid"]), SYNTHETIC_TEMP_FAIL])
        counters = {}
        guard.add_events(counters, events)
        first = copy.deepcopy(counters)
        guard.add_events(counters, events)
        self.assertEqual(counters, first)
        reloaded = json.loads(json.dumps(counters))
        guard.add_events(reloaded, events)
        self.assertEqual(reloaded, first)

    def test_duplicates_within_one_batch_are_counted_once(self):
        lines = [queued(1, "a@x.invalid", ["b@y.invalid"]),
                 outcome("delivery.delivered", 1, "a@x.invalid", "b@y.invalid")]
        self.assertEqual(counted(*(lines * 3)), counted(*lines))

    def test_rejection_and_dsn_for_one_recipient_count_once(self):
        counters = counted(
            find_line("queue.authenticated-message-queued", REJECTED_QID),
            find_line("delivery.message-rejected", REJECTED_QID),
            find_line("delivery.dsn-perm-fail", REJECTED_QID),
        )
        when = datetime(2026, 10, 31, 16, 31, tzinfo=timezone.utc)
        self.assertEqual(
            guard.sender_stats(counters, "sender1@platform.invalid", when),
            guard.Stats(attempts=1, delivered=0, perm_fail=1, policy_blocks=1, recipients=1,
                        policy_domains=1),
        )

    def entry_after(self, *outcomes):
        counters = counted(queued(1, "a@x.invalid", ["b@y.invalid"]))
        for line in outcomes:  # one call each: outcomes arrive in different runs
            guard.add_events(counters, parse_all([line]))
        entries = [e for e in counters["a@x.invalid"] if e[4] == "1|b@y.invalid"]
        self.assertEqual(len(entries), 1)
        return entries[0]

    def result(self, event_id, minutes, **kwargs):
        return outcome(event_id, 1, "a@x.invalid", "b@y.invalid",
                       ts=NOW + timedelta(minutes=minutes), **kwargs)

    def test_perm_fail_replaces_temp_fail(self):
        entry = self.entry_after(
            self.result("delivery.dsn-temp-fail", 0, code=421),
            self.result("delivery.dsn-perm-fail", 5, code=550),
        )
        self.assertEqual(entry[:2], [(NOW + timedelta(minutes=5)).isoformat(), "perm_fail"])

    def test_delivered_replaces_temp_fail(self):
        entry = self.entry_after(
            self.result("delivery.dsn-temp-fail", 0, code=421),
            self.result("delivery.delivered", 5, code=250),
        )
        self.assertEqual(entry[1], "delivered")

    def test_delivered_and_temp_fail_never_replace_perm_fail(self):
        entry = self.entry_after(
            self.result("delivery.dsn-perm-fail", 0, code=550),
            self.result("delivery.delivered", 5, code=250),
            self.result("delivery.dsn-temp-fail", 6, code=421),
        )
        self.assertEqual(entry[:2], [NOW.isoformat(), "perm_fail"])

    def test_a_repeated_outcome_keeps_its_latest_time(self):
        later = self.result("delivery.dsn-temp-fail", 30, code=421)
        earlier = self.result("delivery.dsn-temp-fail", 0, code=421)
        entry = self.entry_after(earlier, later, earlier)
        self.assertEqual(entry[0], (NOW + timedelta(minutes=30)).isoformat())

    def test_policy_flag_is_ored(self):
        blocked = self.result("delivery.dsn-temp-fail", 0, code=421, details="blocked")
        plain = self.result("delivery.dsn-perm-fail", 5, code=550, details="5.1.1 unknown")
        self.assertIs(self.entry_after(blocked, plain)[3], True)
        self.assertIs(self.entry_after(plain, blocked)[3], True)

    def test_hostname_reaches_the_policy_check(self):
        def flag(host):
            return self.entry_after(self.result(
                "delivery.dsn-temp-fail", 0, code=421, details="4.7.0 later", hostname=host))[3]
        self.assertIs(flag(GMAIL), True)
        self.assertIs(flag("mx.example.invalid"), False)

    def test_outcome_listed_before_its_submission_still_counts(self):
        counters = counted(
            outcome("delivery.delivered", 1, "a@x.invalid", "b@y.invalid"),
            queued(1, "a@x.invalid", ["b@y.invalid"]),
        )
        self.assertEqual(guard.sender_stats(counters, "a@x.invalid", NOW).delivered, 1)

    def test_stats_meaning(self):
        lines = [queued(1, "a@x.invalid", ["b@y.invalid", "c@y.invalid", "d@y.invalid"]),
                 queued(2, "a@x.invalid", ["e@y.invalid", "f@y.invalid"])]
        lines += [outcome("delivery.dsn-perm-fail", 1, "a@x.invalid", r, code=550,
                          details="blocked")
                  for r in ("b@y.invalid", "c@y.invalid", "d@y.invalid")]
        lines += [
            outcome("delivery.delivered", 2, "a@x.invalid", "e@y.invalid", code=250),
            outcome("delivery.dsn-temp-fail", 2, "a@x.invalid", "f@y.invalid", code=451,
                    details="try later"),
        ]
        self.assertEqual(
            guard.sender_stats(counted(*lines), "a@x.invalid", NOW),
            guard.Stats(attempts=4, delivered=1, perm_fail=3, policy_blocks=1, recipients=5,
                        policy_domains=1),
        )

    def test_unknown_sender_has_empty_stats(self):
        self.assertEqual(guard.sender_stats({}, "a@x.invalid", NOW), guard.Stats(0, 0, 0, 0, 0))

    def test_stats_ignore_entries_outside_the_window(self):
        counters = counted(
            queued(1, "a@x.invalid", ["b@y.invalid"], ts=NOW - timedelta(minutes=61)),
            queued(2, "a@x.invalid", ["c@y.invalid"], ts=NOW - timedelta(minutes=59)),
        )
        self.assertEqual(guard.sender_stats(counters, "a@x.invalid", NOW).recipients, 1)

    def test_prune_drops_entries_older_than_window(self):
        old, recent = NOW - timedelta(minutes=61), NOW - timedelta(minutes=59)
        counters = counted(
            queued(1, "a@x.invalid", ["b@y.invalid"], ts=old),
            queued(2, "a@x.invalid", ["c@y.invalid"], ts=recent),
            queued(3, "gone@x.invalid", ["c@y.invalid"], ts=old),
        )
        guard.prune(counters, NOW, timedelta(minutes=60))
        self.assertEqual(senders(counters), ["a@x.invalid"])
        self.assertEqual([e[4] for e in counters["a@x.invalid"]], ["2"])
        # queue ids outlive the window: the queue retries for days
        self.assertEqual(sorted(counters["_auth_queue_ids"]), ["1", "2", "3"])

    def test_queue_ids_are_kept_for_four_days(self):
        counters = counted(
            queued(1, "a@x.invalid", ["b@y.invalid"], ts=NOW - timedelta(days=4, minutes=1)),
            queued(2, "a@x.invalid", ["c@y.invalid"], ts=NOW - timedelta(days=3, hours=23)),
        )
        guard.prune(counters, NOW, guard.WINDOW)
        self.assertEqual(list(counters["_auth_queue_ids"]), ["2"])
        self.assertEqual(senders(counters), [])
        guard.add_events(counters, parse_all([
            outcome("delivery.dsn-perm-fail", 2, "a@x.invalid", "c@y.invalid", code=550),
        ]))
        self.assertEqual(guard.sender_stats(counters, "a@x.invalid", NOW).perm_fail, 1)

    def test_prune_accepts_empty_counters(self):
        counters = {}
        guard.prune(counters, NOW, guard.WINDOW)
        self.assertEqual(counters, {})


def rejected_without_scalar(recipients, ts=NOW, code=550, details="blocked", qid=1,
                            queue="remote"):
    """A delivery.message-rejected line naming only the envelope list."""
    to = ", ".join('"%s"' % r for r in recipients)
    return (
        "%s INFO Message rejected by remote server (delivery.message-rejected) "
        'queueId = %s, queueName = "%s", from = "a@x.invalid", to = [%s], size = 100, '
        'total = %d, hostname = "%s", code = %d, details = "%s", elapsed = 5ms'
        % (stamp(ts), qid, queue, to, len(recipients), GMAIL, code, details)
    )


class AmbiguousRejectionTest(unittest.TestCase):
    """A rejection naming several envelope recipients cannot say which ones failed."""

    BOTH = ["b@y.invalid", "c@z.invalid"]

    def setUp(self):
        self.submitted = queued(1, "a@x.invalid", self.BOTH)

    def keys(self, counters):
        return sorted(e[4] for e in counters["a@x.invalid"])

    def stats(self, counters, now=NOW):
        return guard.sender_stats(counters, "a@x.invalid", now)

    def test_policy_rejection_records_only_a_message_marker(self):
        for code in (550, 421):
            counters = counted(self.submitted, rejected_without_scalar(self.BOTH, code=code))
            self.assertEqual(self.keys(counters), ["1", "1|*"], code)
            marker = [e for e in counters["a@x.invalid"] if e[4] == "1|*"][0]
            self.assertEqual((marker[0], marker[2], marker[3]), (NOW.isoformat(), 0, True))
            self.assertEqual(
                self.stats(counters),
                guard.Stats(attempts=0, delivered=0, perm_fail=0, policy_blocks=1, recipients=2,
                            policy_domains=2),
            )

    def test_other_rejection_records_nothing(self):
        for code, details in ((550, "5.1.1 user unknown"), (451, "try again later")):
            counters = counted(
                self.submitted,
                rejected_without_scalar(self.BOTH, code=code, details=details),
            )
            self.assertEqual(self.keys(counters), ["1"], code)

    def test_marker_and_dsn_lines_count_the_message_once(self):
        lines = [self.submitted, rejected_without_scalar(self.BOTH)]
        lines += [outcome("delivery.dsn-perm-fail", 1, "a@x.invalid", r, code=550,
                          details="blocked") for r in self.BOTH]
        self.assertEqual(
            self.stats(counted(*lines)),
            guard.Stats(attempts=2, delivered=0, perm_fail=2, policy_blocks=1, recipients=2,
                        policy_domains=2),
        )

    def test_a_delivered_recipient_is_not_overwritten(self):
        counters = counted(
            self.submitted,
            outcome("delivery.delivered", 1, "a@x.invalid", "c@z.invalid", code=250),
            rejected_without_scalar(self.BOTH),
        )
        stats = self.stats(counters)
        self.assertEqual((stats.delivered, stats.perm_fail), (1, 0))

    def test_repeated_marker_is_one_entry_with_the_latest_time(self):
        later = NOW + timedelta(minutes=30)
        events = parse_all([self.submitted,
                            rejected_without_scalar(self.BOTH, code=421),
                            rejected_without_scalar(self.BOTH, code=421, ts=later)])
        counters = {}
        guard.add_events(counters, events)
        first = copy.deepcopy(counters)
        guard.add_events(counters, events)
        self.assertEqual(counters, first)
        self.assertEqual(self.keys(counters), ["1", "1|*"])
        self.assertEqual(self.stats(counters, NOW + timedelta(minutes=80)).policy_blocks, 1)
        guard.prune(counters, NOW + timedelta(minutes=91), guard.WINDOW)
        self.assertEqual(senders(counters), [])

    def test_marker_needs_an_authenticated_remote_message(self):
        self.assertEqual(senders(counted(rejected_without_scalar(self.BOTH))), [])
        counters = counted(self.submitted, rejected_without_scalar(self.BOTH, queue="report"))
        self.assertEqual(self.keys(counters), ["1"])

    def test_single_recipient_rejection_records_the_outcome(self):
        for code, kind in ((550, "perm_fail"), (421, "temp_fail")):
            counters = counted(queued(1, "a@x.invalid", ["b@y.invalid"]),
                               rejected_without_scalar(["b@y.invalid"], code=code))
            self.assertEqual(self.keys(counters), ["1", "1|b@y.invalid"])
            entry = [e for e in counters["a@x.invalid"] if e[4] == "1|b@y.invalid"][0]
            self.assertEqual(entry[1:4], [kind, 1, True])

    def test_marker_counts_the_domains_its_line_carries(self):  # F6a
        counters = counted(self.submitted, rejected_without_scalar(self.BOTH))
        self.assertEqual(self.stats(counters).policy_domains, 2)

    def test_marker_without_domains_takes_them_from_its_submission(self):  # F6a
        counters = counted(self.submitted, rejected_without_scalar(self.BOTH))
        for entry in counters["a@x.invalid"]:
            del entry[5:]  # as saved before domains were kept
        self.assertEqual(self.stats(counters).policy_domains, 0)  # nothing to go on
        counters = counted(self.submitted, rejected_without_scalar(self.BOTH))
        [marker] = [e for e in counters["a@x.invalid"] if e[4] == "1|*"]
        del marker[5:]
        self.assertEqual(self.stats(counters).policy_domains, 2)

    def test_scalar_to_makes_a_rejection_unambiguous(self):
        line = rejected_without_scalar(self.BOTH).replace(
            "code = 550", 'to = "c@z.invalid", code = 550')
        counters = counted(self.submitted, line)
        self.assertEqual(self.keys(counters), ["1", "1|c@z.invalid"])


# Made-up values: nothing here is a real credential.
REQUIRED_ENV = {
    "STALWART_URL": "https://stalwart.invalid",
    "STALWART_API_KEY": "fake-api-key-5c1d",
    "ADMIN_EMAILS": "ops@platform.invalid",
    "SMTP_HOST": "mail.platform.invalid",
    "SMTP_USER": "alerts@platform.invalid",
    "SMTP_PASSWORD": "fake-smtp-password-9f2a",
}
SECRETS = (REQUIRED_ENV["STALWART_API_KEY"], REQUIRED_ENV["SMTP_PASSWORD"])
PLATFORM_SENDERS = {
    "admin@murzaktech.tech", "alerts@murzaktech.tech", "postmaster@murzaktech.tech",
}
INTEGER_KEYS = (
    "SMTP_PORT", "POLICY_BLOCKS", "BOUNCE_MIN", "VOLUME_PER_HOUR", "YOUNG_DAYS",
    "YOUNG_VOLUME_PER_HOUR",
)


def env_text(**changes):
    """An env file with the required keys; a value of None leaves the key out."""
    env = dict(REQUIRED_ENV, **changes)
    return "".join("%s=%s\n" % (key, value) for key, value in env.items() if value is not None)


def load_env(content):
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory) / "mail-guard.env"
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return guard.load_config(path)


class LoadConfigTest(unittest.TestCase):
    def error(self, content):
        with self.assertRaises(guard.ConfigError) as caught:
            load_env(content)
        return caught.exception

    def assert_hidden(self, error, *values):
        """Neither the message nor a printed traceback shows any of the values."""
        shown = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        for value in values:
            self.assertNotIn(value, str(error))
            self.assertNotIn(value, repr(error))
            self.assertNotIn(value, shown)

    def test_load_config_defaults_and_overrides(self):
        cfg = load_env(env_text())
        self.assertEqual(
            (cfg.stalwart_url, cfg.stalwart_key, cfg.stalwart_auth, cfg.stalwart_user),
            ("https://stalwart.invalid", "fake-api-key-5c1d", "bearer", ""),
        )
        self.assertEqual(
            (cfg.smtp_host, cfg.smtp_port, cfg.smtp_user, cfg.smtp_password),
            ("mail.platform.invalid", 465, "alerts@platform.invalid",
             "fake-smtp-password-9f2a"),
        )
        self.assertEqual(cfg.admin_emails, ["ops@platform.invalid"])
        self.assertEqual(cfg.alerts_from, "alerts@murzaktech.tech")
        self.assertEqual(cfg.exempt, frozenset(PLATFORM_SENDERS))
        self.assertEqual((cfg.ip, cfg.domain), ("187.124.217.78", "murzaktech.tech"))
        for removed in ("cap_normal", "cap_young", "cap_platform"):  # F8
            self.assertFalse(hasattr(cfg, removed), removed)
        self.assertEqual(cfg.state_dir, pathlib.Path("/var/lib/murzak/mail-guard"))
        self.assertEqual((cfg.policy_blocks, cfg.bounce_min, cfg.bounce_rate), (3, 10, 0.25))
        self.assertEqual(
            (cfg.volume_per_hour, cfg.young_days, cfg.young_volume_per_hour), (200, 14, 60))

        cfg = load_env(env_text(
            STALWART_AUTH="basic", STALWART_API_USER="apiuser",
            ADMIN_EMAILS="one@platform.invalid, two@platform.invalid,",
            SMTP_PORT="587", ALERTS_FROM="guard@platform.invalid",
            EXEMPT_SENDERS="news@platform.invalid, billing@platform.invalid",
            GUARD_IP="192.0.2.7", GUARD_DOMAIN="platform.invalid", STATE_DIR="/tmp/guard",
            POLICY_BLOCKS="4", BOUNCE_MIN="11", BOUNCE_RATE="0.5", VOLUME_PER_HOUR="201",
            YOUNG_DAYS="15", YOUNG_VOLUME_PER_HOUR="61",
        ))
        self.assertEqual((cfg.stalwart_auth, cfg.stalwart_user), ("basic", "apiuser"))
        self.assertEqual(cfg.admin_emails, ["one@platform.invalid", "two@platform.invalid"])
        self.assertEqual(cfg.smtp_port, 587)
        self.assertEqual(cfg.alerts_from, "guard@platform.invalid")
        self.assertEqual(
            cfg.exempt,
            PLATFORM_SENDERS | {"news@platform.invalid", "billing@platform.invalid"},
        )
        self.assertEqual((cfg.ip, cfg.domain), ("192.0.2.7", "platform.invalid"))
        self.assertEqual(cfg.state_dir, pathlib.Path("/tmp/guard"))
        self.assertEqual((cfg.policy_blocks, cfg.bounce_min, cfg.bounce_rate), (4, 11, 0.5))
        self.assertEqual(
            (cfg.volume_per_hour, cfg.young_days, cfg.young_volume_per_hour), (201, 15, 61))

    def test_file_syntax(self):
        lines = [
            "ADMIN_EMAILS=ops@platform.invalid",  # first line, behind the byte order mark
            "# comment", "", "   # indented comment", "a line without an equals sign",
            "STALWART_AUTH=BEARER",
            "  STALWART_URL = https://stalwart.invalid/  ",
            'STALWART_API_KEY="key=with#signs"',
            "SMTP_PASSWORD='quoted password'",
            "SMTP_HOST=mail.platform.invalid",
            "SMTP_USER=alerts@platform.invalid",
            "#SMTP_PORT=25",
            "POLICY_BLOCKS=",
        ]
        # A Windows editor's byte order mark and line endings change nothing.
        cfg = load_env("\r\n".join(lines).encode("utf-8-sig"))
        self.assertEqual(cfg.stalwart_auth, "bearer")
        self.assertEqual(cfg.stalwart_url, "https://stalwart.invalid")
        self.assertEqual(cfg.stalwart_key, "key=with#signs")
        self.assertEqual(cfg.smtp_password, "quoted password")
        self.assertEqual((cfg.smtp_port, cfg.policy_blocks), (465, 3))

    def test_missing_required_key_raises_without_value(self):
        for key in REQUIRED_ENV:
            for value in (None, ""):
                error = self.error(env_text(**{key: value}))
                self.assertIn(key, str(error))
                self.assert_hidden(error, *SECRETS)
                self.assertIsInstance(error, guard.GuardError)

    def test_every_missing_key_is_named(self):
        message = str(self.error(""))
        for key in REQUIRED_ENV:
            self.assertIn(key, message)
        self.assertNotIn("STALWART_API_USER", message)

    def test_admin_emails_with_no_address_counts_as_missing(self):
        self.assertIn("ADMIN_EMAILS", str(self.error(env_text(ADMIN_EMAILS=" , "))))

    def test_api_user_is_required_only_for_basic_auth(self):
        error = self.error(env_text(STALWART_AUTH="basic"))
        self.assertIn("STALWART_API_USER", str(error))
        self.assert_hidden(error, *SECRETS)
        self.assertEqual(load_env(env_text(STALWART_AUTH="bearer")).stalwart_user, "")

    def test_unknown_auth_is_rejected_without_the_value(self):
        error = self.error(env_text(STALWART_AUTH="misplaced-secret"))
        self.assertIn("STALWART_AUTH", str(error))
        self.assert_hidden(error, "misplaced-secret", *SECRETS)

    def test_malformed_number_names_the_key_not_the_value(self):
        for key in INTEGER_KEYS + ("BOUNCE_RATE",):
            error = self.error(env_text(**{key: "misplaced-secret"}))
            self.assertIn(key, str(error))
            self.assert_hidden(error, "misplaced-secret", *SECRETS)
        for key in INTEGER_KEYS:
            self.assertIn(key, str(self.error(env_text(**{key: "2.5"}))))

    def test_out_of_range_number_is_rejected(self):
        # A zero threshold would pause every sender.
        for key in INTEGER_KEYS:
            self.assertIn(key, str(self.error(env_text(**{key: "-1"}))))
            if key != "YOUNG_DAYS":
                self.assertIn(key, str(self.error(env_text(**{key: "0"}))))
        self.assertIn("SMTP_PORT", str(self.error(env_text(SMTP_PORT="65536"))))
        for value in ("-0.1", "0", "1.01", "25", "nan", "inf"):
            self.assertIn("BOUNCE_RATE", str(self.error(env_text(BOUNCE_RATE=value))))

    def test_range_limits_are_accepted(self):
        cfg = load_env(env_text(YOUNG_DAYS="0", BOUNCE_RATE="1", SMTP_PORT="65535",
                                POLICY_BLOCKS="1"))
        self.assertEqual(
            (cfg.young_days, cfg.bounce_rate, cfg.smtp_port, cfg.policy_blocks),
            (0, 1.0, 65535, 1),
        )

    def test_address_lists_reject_anything_but_plain_addresses(self):  # F5
        bad = ("ops", "ops@", "@platform.invalid", "a@b@platform.invalid",
               "ops @platform.invalid", "ops\t@platform.invalid", '"Ops"@platform.invalid',
               "Ops <ops@platform.invalid>", "'ops@platform.invalid'x",
               "ops@platform.invalid #note", "ops@platform.invalid;two@platform.invalid",
               "ok@platform.invalid, misplaced-secret")
        for key in ("ADMIN_EMAILS", "EXEMPT_SENDERS"):
            for value in bad:
                error = self.error(env_text(**{key: value}))
                self.assertIn(key, str(error), value)
                self.assert_hidden(error, value, "misplaced-secret", *SECRETS)
        cfg = load_env(env_text(ADMIN_EMAILS='"one@platform.invalid,two@platform.invalid"',
                                EXEMPT_SENDERS=" News@Platform.invalid ,"))
        self.assertEqual(cfg.admin_emails, ["one@platform.invalid", "two@platform.invalid"])
        self.assertIn("news@platform.invalid", cfg.exempt)

    def test_export_lines_are_rejected_naming_the_key(self):  # F5
        for line in ("export SMTP_PORT=2525", "export  SMTP_PASSWORD=misplaced-secret"):
            error = self.error(env_text() + line + "\n")
            self.assertIn("export", str(error))
            self.assertIn(line.split()[1].partition("=")[0], str(error))
            self.assert_hidden(error, "2525", "misplaced-secret", *SECRETS)

    def test_unknown_keys_are_rejected_naming_the_key(self):  # F5, F8
        for key in ("SMTP_PASWORD", "MAIL_OUTBOUND_PER_HOUR", "MAIL_OUTBOUND_YOUNG_PER_HOUR",
                    "CAP_PLATFORM", "POLICY_BLOCK"):
            for value in ("misplaced-secret", ""):
                error = self.error(env_text(**{key: value}))
                self.assertIn(key, str(error))
                self.assert_hidden(error, "misplaced-secret", *SECRETS)

    def test_a_line_that_is_not_a_setting_is_rejected_without_its_text(self):  # F5
        error = self.error(env_text() + "hunter2 secret words=misplaced-secret\n")
        self.assertIn("line 7", str(error))
        self.assert_hidden(error, "hunter2", "secret words", "misplaced-secret", *SECRETS)

    def test_runbook_template_is_accepted(self):  # F5: the README's settings template
        readme = BIN.parent / "README.md"
        if not readme.exists():  # on the VPS only bin/ and test/ are copied
            self.skipTest("deploy/vps/README.md not present")
        text = readme.read_text(encoding="utf-8").replace("\r\n", "\n")
        start = text.index("cat > /etc/murzak/mail-guard.env' <<'EOF'\n")
        template = text[start:].split("\n", 1)[1].split("\nEOF\n", 1)[0]
        keys = [line.partition("=")[0] for line in template.split("\n")]
        self.assertIn("ADMIN_EMAILS", keys)
        self.assertTrue(all(line.endswith("=") for line in template.split("\n")))
        filled = "\n".join(
            "%s=%s" % (key, REQUIRED_ENV.get(key, "")) for key in keys) + "\n"
        cfg = load_env(filled)  # every template key is known; empty means default
        self.assertEqual(cfg.admin_emails, ["ops@platform.invalid"])
        self.assertEqual(cfg.policy_blocks, 3)

    def test_missing_file_raises_config_error(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(guard.ConfigError):
                guard.load_config(pathlib.Path(directory) / "absent.env")

    def test_undecodable_file_raises_without_its_content(self):
        error = self.error(env_text().encode("utf-8") + b"OTHER=\xff\n")
        self.assert_hidden(error, *SECRETS)

    def test_repr_and_str_hide_secrets(self):
        cfg = load_env(env_text())
        for shown in (repr(cfg), str(cfg), "%s %r" % (cfg, [cfg])):
            for secret in SECRETS:
                self.assertNotIn(secret, shown)
        self.assertIn("stalwart.invalid", repr(cfg))

    def test_default_config_path(self):
        self.assertEqual(guard.DEFAULT_CONFIG, pathlib.Path("/etc/murzak/mail-guard.env"))


def make_config(**changes):
    values = dict(
        stalwart_url="https://stalwart.invalid", stalwart_key="fake-api-key-5c1d",
        admin_emails=["ops@platform.invalid"], smtp_host="mail.platform.invalid",
        smtp_user="alerts@platform.invalid", smtp_password="fake-smtp-password-9f2a",
    )
    return guard.Config(**dict(values, **changes))


class ExemptTest(unittest.TestCase):
    def test_exempt_matches_case_insensitively(self):
        cfg = load_env(env_text(EXEMPT_SENDERS="News@Client.Invalid"))
        for sender in ("news@client.invalid", "NEWS@CLIENT.INVALID",
                       "Admin@MurzakTech.Tech", "postmaster@murzaktech.tech"):
            self.assertTrue(guard.is_exempt(sender, cfg), sender)
        for sender in ("user@client.invalid", "admin@murzaktech.tech.invalid", ""):
            self.assertFalse(guard.is_exempt(sender, cfg), sender)

    def test_every_address_at_the_platform_domain_is_exempt(self):  # F4
        cfg = make_config()
        for sender in ("xadmin@murzaktech.tech", "Support@MurzakTech.Tech", "billing@murzaktech.tech"):
            self.assertTrue(guard.is_exempt(sender, cfg), sender)
        # Subdomains are customers' (the runbook's live pause test uses test.murzaktech.tech).
        for sender in ("guardprobe@test.murzaktech.tech", "a@xmurzaktech.tech",
                       "a@murzaktech.tech.invalid", "murzaktech.tech", "a@murzaktech.techx"):
            self.assertFalse(guard.is_exempt(sender, cfg), sender)
        other = make_config(domain="platform.invalid")
        self.assertTrue(guard.is_exempt("anyone@platform.invalid", other))
        self.assertTrue(guard.is_exempt("admin@murzaktech.tech", other))  # defaults stay

    def test_platform_defaults_can_never_be_removed(self):
        for cfg in (
            load_env(env_text(EXEMPT_SENDERS="other@client.invalid")),
            make_config(exempt=frozenset()),
            make_config(exempt=frozenset({"Other@Client.Invalid"})),
        ):
            for sender in PLATFORM_SENDERS:
                self.assertTrue(guard.is_exempt(sender, cfg), sender)
        self.assertTrue(guard.is_exempt("other@client.invalid", cfg))


def stats(attempts=0, perm_fail=0, policy_blocks=0, recipients=0, policy_domains=2):
    return guard.Stats(attempts=attempts, delivered=attempts - perm_fail, perm_fail=perm_fail,
                       policy_blocks=policy_blocks, recipients=recipients,
                       policy_domains=policy_domains)


class DecideTest(unittest.TestCase):
    OLD = NOW - timedelta(days=400)

    def fired(self, seen, created_at=OLD, cfg=None):
        trigger = guard.decide(seen, created_at, cfg or make_config(), NOW)
        return None if trigger is None else trigger.name

    def days_old(self, days):
        return NOW - timedelta(days=days)

    def test_quiet_sender_fires_nothing(self):
        self.assertIsNone(self.fired(stats()))

    def test_two_policy_blocks_do_not_fire(self):
        self.assertIsNone(self.fired(stats(policy_blocks=2)))

    def test_three_policy_blocks_fire(self):
        self.assertEqual(self.fired(stats(policy_blocks=3)), "policy_blocks")

    def test_policy_blocks_from_one_recipient_domain_do_not_fire(self):  # F6a
        self.assertIsNone(self.fired(stats(policy_blocks=30, policy_domains=1)))
        self.assertIsNone(self.fired(stats(policy_blocks=30, policy_domains=0)))
        self.assertEqual(self.fired(stats(policy_blocks=3, policy_domains=5)), "policy_blocks")

    def test_policy_trigger_can_be_left_out(self):  # F6b
        seen = stats(policy_blocks=5, recipients=200)
        self.assertEqual(guard.decide(seen, self.OLD, make_config(), NOW, policy=False).name,
                         "volume")
        self.assertIsNone(guard.decide(stats(policy_blocks=5), self.OLD, make_config(), NOW,
                                       policy=False))

    def test_bounce_rate_at_the_limit_fires(self):
        self.assertEqual(self.fired(stats(attempts=40, perm_fail=10)), "bounce_surge")

    def test_bounce_rate_under_the_limit_does_not_fire(self):
        self.assertIsNone(self.fired(stats(attempts=41, perm_fail=10)))

    def test_too_few_bounces_do_not_fire(self):
        self.assertIsNone(self.fired(stats(attempts=9, perm_fail=9)))

    def test_ten_bounces_fire(self):
        self.assertEqual(self.fired(stats(attempts=10, perm_fail=10)), "bounce_surge")

    def test_199_recipients_do_not_fire(self):
        self.assertIsNone(self.fired(stats(recipients=199)))

    def test_200_recipients_fire(self):
        self.assertEqual(self.fired(stats(recipients=200)), "volume")

    def test_young_mailbox_under_its_limit_does_not_fire(self):
        self.assertIsNone(self.fired(stats(recipients=59), self.days_old(13)))

    def test_young_mailbox_at_its_limit_fires(self):
        self.assertEqual(self.fired(stats(recipients=60), self.days_old(13)), "young_volume")

    def test_older_mailbox_is_not_young(self):
        self.assertIsNone(self.fired(stats(recipients=60), self.days_old(15)))

    def test_young_means_under_young_days(self):
        seen = stats(recipients=60)
        almost = self.days_old(14) + timedelta(seconds=1)
        self.assertEqual(self.fired(seen, almost), "young_volume")
        self.assertIsNone(self.fired(seen, self.days_old(14)))

    def test_unknown_creation_time_is_not_young(self):
        self.assertIsNone(self.fired(stats(recipients=60), None))
        self.assertEqual(self.fired(stats(recipients=200), None), "volume")

    def test_policy_block_wins_when_several_fire(self):
        young = self.days_old(1)
        everything = dict(attempts=10, perm_fail=10, policy_blocks=3, recipients=200)
        self.assertEqual(self.fired(stats(**everything), young), "policy_blocks")
        everything["policy_blocks"] = 0
        self.assertEqual(self.fired(stats(**everything), young), "bounce_surge")
        everything.update(attempts=0, perm_fail=0)
        self.assertEqual(self.fired(stats(**everything), young), "young_volume")
        self.assertEqual(self.fired(stats(**everything)), "volume")

    def test_thresholds_come_from_config(self):
        cfg = make_config(policy_blocks=1, bounce_min=2, bounce_rate=0.1, volume_per_hour=5,
                          young_days=30, young_volume_per_hour=3)
        self.assertEqual(self.fired(stats(policy_blocks=1), cfg=cfg), "policy_blocks")
        self.assertEqual(self.fired(stats(attempts=20, perm_fail=2), cfg=cfg), "bounce_surge")
        self.assertIsNone(self.fired(stats(attempts=21, perm_fail=2), cfg=cfg))
        self.assertEqual(self.fired(stats(recipients=5), cfg=cfg), "volume")
        self.assertEqual(
            self.fired(stats(recipients=3), self.days_old(20), cfg), "young_volume")

    def test_detail_holds_counts_only(self):
        cfg = make_config()
        young = self.days_old(1)
        cases = [
            (stats(policy_blocks=4, policy_domains=3), self.OLD,
             "4 messages to 3 recipient domains blocked by policy in 60 min"),
            (stats(attempts=30, perm_fail=12), self.OLD,
             "12 of 30 delivery attempts failed permanently in 60 min"),
            (stats(recipients=75), young,
             "75 external recipients in 60 min from a new mailbox"),
            (stats(recipients=250), self.OLD,
             "250 external recipients in 60 min"),
        ]
        for seen, created_at, detail in cases:
            self.assertEqual(guard.decide(seen, created_at, cfg, NOW).detail, detail)


# ---- Stalwart API ----

API_KEY = "fake-api-key-5c1d"
INHERIT = {"@type": "Inherit"}


class FakeResponse:
    def __init__(self, body, status=200):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeStalwart:
    """An opener that records requests and answers x:Account and x:Domain calls."""

    def __init__(self, accounts=(), domains=None):
        self.accounts = {a["id"]: copy.deepcopy(a) for a in accounts}
        self.domains = domains or {"b": "platform.invalid", "c": "client.invalid"}
        self.requests = []
        self.ignore_updates = False  # accept a /set but keep the old value
        self.fail_with = None  # (status, body) for every request

    def __call__(self, request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        self.requests.append({"url": request.full_url, "headers": dict(request.header_items()),
                              "body": body, "timeout": timeout})
        if self.fail_with:
            status, text = self.fail_with
            raise urllib.error.HTTPError(request.full_url, status, "error", {},
                                         io.BytesIO(text.encode("utf-8")))
        answers = [[name, self.answer(name, args), call_id]
                   for name, args, call_id in body["methodCalls"]]
        return FakeResponse(json.dumps({"methodResponses": answers}).encode("utf-8"))

    def answer(self, name, args):
        if name == "x:Domain/get":
            return {"list": [{"id": i, "name": n} for i, n in self.domains.items()]}
        if name == "x:Account/get":
            ids = args.get("ids")
            found = [copy.deepcopy(a) for i, a in self.accounts.items() if ids is None or i in ids]
            return {"list": found,
                    "notFound": [i for i in ids or [] if i not in self.accounts]}
        if name == "x:Account/set":
            updated, not_updated = {}, {}
            for ident, patch in args.get("update", {}).items():
                if ident not in self.accounts:
                    not_updated[ident] = {"type": "notFound"}
                    continue
                if not self.ignore_updates:
                    self.accounts[ident].update(copy.deepcopy(patch))
                updated[ident] = None
            return {"updated": updated, "notUpdated": not_updated}
        return {"type": "unknownMethod"}

    def calls(self, name):
        return [args for request in self.requests
                for method, args, _ in request["body"]["methodCalls"] if method == name]


def account(ident, address, aliases=None, **extra):
    return dict({"id": ident, "name": address.partition("@")[0], "domainId": "c",
                 "emailAddress": address, "aliases": aliases or {},
                 "roles": {"@type": "User"}, "permissions": dict(INHERIT),
                 "createdAt": "2026-11-01T10:00:00Z"}, **extra)


class StalwartApiTest(unittest.TestCase):
    def api(self, fake, **changes):
        return guard.StalwartApi(make_config(**changes), opener=fake)

    def test_call_posts_jmap_core_to_the_endpoint(self):
        fake = FakeStalwart()
        responses = self.api(fake).call([["x:Domain/get", {"ids": None}, "c0"]])
        self.assertEqual(responses[0][0], "x:Domain/get")
        request = fake.requests[0]
        self.assertEqual(request["url"], "https://stalwart.invalid/jmap")
        self.assertEqual(request["body"]["using"], ["urn:ietf:params:jmap:core"])
        self.assertIsNotNone(request["timeout"])

    def test_find_account_matches_alias_case_insensitive(self):
        fake = FakeStalwart([
            account("a1", "owner@client.invalid"),
            account("a2", "Shop@Client.Invalid",
                    aliases={"0": {"name": "Sales", "domainId": "c", "enabled": True},
                             "1": {"name": "info", "domainId": "b"}}),
        ])
        api = self.api(fake)
        self.assertEqual(api.find_account("SHOP@client.invalid")["id"], "a2")
        self.assertEqual(api.find_account("sales@CLIENT.invalid")["id"], "a2")
        self.assertEqual(api.find_account("info@platform.invalid")["id"], "a2")
        self.assertEqual(api.find_account("owner@client.invalid")["id"], "a1")
        self.assertIsNone(api.find_account("info@client.invalid"))  # alias is on the other domain
        self.assertIsNone(api.find_account("nobody@client.invalid"))

    def test_find_account_matches_the_live_alias_shape(self):  # R59
        fake = FakeStalwart([
            account("a1", "owner@client.invalid", aliases={"0": {
                "enabled": True, "name": "guardalias", "domainId": "c", "description": None}},
                **{"@type": "User"}),
        ])
        api = self.api(fake)
        self.assertEqual(api.find_account("GuardAlias@client.invalid")["id"], "a1")
        self.assertIsNone(api.find_account("guardalias@platform.invalid"))

    def test_find_account_accepts_alias_list_and_address_strings(self):
        fake = FakeStalwart([
            account("a1", "one@client.invalid", aliases=[{"name": "two", "domainId": "c"}]),
            account("a2", "three@client.invalid", aliases=["Four@Client.invalid"]),
        ])
        api = self.api(fake)
        self.assertEqual(api.find_account("two@client.invalid")["id"], "a1")
        self.assertEqual(api.find_account("four@client.invalid")["id"], "a2")

    def test_set_permissions_reads_back_and_raises_on_mismatch(self):
        fake = FakeStalwart([account("a1", "owner@client.invalid")])
        api = self.api(fake)
        paused = guard.paused_permissions(INHERIT)
        api.set_permissions("a1", paused)
        self.assertEqual(fake.calls("x:Account/set"),
                         [{"update": {"a1": {"permissions": paused}}}])
        self.assertEqual(fake.calls("x:Account/get")[-1]["ids"], ["a1"])  # read back
        self.assertEqual(fake.accounts["a1"]["permissions"], paused)

        fake.ignore_updates = True  # the server accepts the update but keeps the old value
        with self.assertRaises(guard.StalwartError) as caught:
            api.set_permissions("a1", INHERIT)
        self.assertIsInstance(caught.exception, guard.GuardError)

    def test_get_account_by_id_or_none_when_reported_missing(self):
        api = self.api(FakeStalwart([account("a1", "owner@client.invalid")]))
        self.assertEqual(api.get_account("a1")["emailAddress"], "owner@client.invalid")
        self.assertIsNone(api.get_account("gone"))

    def test_get_account_raises_when_the_answer_does_not_say(self):
        fake = FakeStalwart()
        for answer in ({}, {"list": []}, {"list": [], "notFound": ["other"]}):
            fake.answer = lambda name, args, answer=answer: answer
            with self.assertRaises(guard.StalwartError):
                self.api(fake).get_account("a1")

    def test_set_permissions_raises_when_the_update_is_refused(self):
        api = self.api(FakeStalwart([account("a1", "owner@client.invalid")]))
        with self.assertRaises(guard.StalwartError) as caught:
            api.set_permissions("missing", guard.paused_permissions(INHERIT))
        self.assertIn("notFound", str(caught.exception))

    def test_read_back_ignores_empty_maps_the_server_adds(self):
        fake = FakeStalwart([account("a1", "owner@client.invalid")])
        original = fake.answer

        def answer(name, args):
            result = original(name, args)
            if name == "x:Account/get":
                for item in result["list"]:
                    item["permissions"].setdefault("enabledPermissions", {})
            return result

        fake.answer = answer
        value = {"@type": "Merge", "disabledPermissions": {"emailSend": True}}
        self.api(fake).set_permissions("a1", value)  # does not raise

    def test_api_key_never_in_error_message(self):
        fake = FakeStalwart()
        fake.fail_with = (500, '{"type":"serverFail","detail":"bad key %s"}' % API_KEY)
        for auth, user in (("bearer", ""), ("basic", "admin")):
            api = self.api(fake, stalwart_auth=auth, stalwart_user=user)
            with self.assertRaises(guard.StalwartError) as caught:
                api.find_account("owner@client.invalid")
            error = caught.exception
            text = str(error) + repr(error) + "".join(
                traceback.format_exception(type(error), error, error.__traceback__))
            self.assertNotIn(API_KEY, text)
            self.assertIn("500", str(error))
            self.assertIsNone(error.__cause__)
            self.assertTrue(error.__context__ is None or error.__suppress_context__)

    def test_transport_error_hides_the_key(self):
        def opener(request, timeout=None):
            raise OSError("reset while sending %s" % request.get_header("Authorization"))

        api = guard.StalwartApi(make_config(), opener=opener)
        with self.assertRaises(guard.StalwartError) as caught:
            api.call([["x:Domain/get", {"ids": None}, "c0"]])
        self.assertNotIn(API_KEY, str(caught.exception))

    def test_method_error_raises_with_its_type_only(self):
        def opener(request, timeout=None):
            body = {"methodResponses": [
                ["error", {"type": "forbidden", "description": "key " + API_KEY}, "c0"]]}
            return FakeResponse(json.dumps(body).encode("utf-8"))

        with self.assertRaises(guard.StalwartError) as caught:
            guard.StalwartApi(make_config(), opener=opener).find_account("a@client.invalid")
        self.assertIn("forbidden", str(caught.exception))
        self.assertNotIn(API_KEY, str(caught.exception))

    def test_malformed_response_raises(self):
        api = guard.StalwartApi(make_config(),
                                opener=lambda request, timeout=None: FakeResponse(b"<html>"))
        with self.assertRaises(guard.StalwartError):
            api.call([["x:Domain/get", {"ids": None}, "c0"]])

    def test_bearer_and_basic_auth_headers(self):
        fake = FakeStalwart()
        self.api(fake).call([["x:Domain/get", {"ids": None}, "c0"]])
        self.assertEqual(fake.requests[-1]["headers"]["Authorization"], "Bearer " + API_KEY)
        self.api(fake, stalwart_auth="basic", stalwart_user="admin").call(
            [["x:Domain/get", {"ids": None}, "c0"]])
        expected = "Basic " + base64.b64encode(("admin:" + API_KEY).encode()).decode()
        self.assertEqual(fake.requests[-1]["headers"]["Authorization"], expected)

    def test_repr_hides_the_key(self):
        api = self.api(FakeStalwart())
        self.assertNotIn(API_KEY, repr(api) + str(api))


class PausedPermissionsTest(unittest.TestCase):
    def test_paused_value_disables_only_email_send(self):
        value = guard.PAUSED_PERMISSIONS
        self.assertEqual(value.get("disabledPermissions"), {"emailSend": True})
        self.assertNotEqual(value["@type"], "Inherit")

    def test_from_inherit_gives_a_copy_of_the_paused_value(self):
        value = guard.paused_permissions({"@type": "Inherit"})
        self.assertEqual(value, guard.PAUSED_PERMISSIONS)
        value["disabledPermissions"]["other"] = True
        self.assertNotIn("other", guard.PAUSED_PERMISSIONS["disabledPermissions"])

    def test_keeps_existing_custom_permissions(self):
        current = {"@type": guard.PAUSED_PERMISSIONS["@type"],
                   "enabledPermissions": {"emailSend": True, "jmapEmailGet": True},
                   "disabledPermissions": {"interactAi": True}}
        value = guard.paused_permissions(current)
        self.assertEqual(value["@type"], current["@type"])
        self.assertEqual(value["enabledPermissions"], {"jmapEmailGet": True})
        self.assertEqual(value["disabledPermissions"], {"interactAi": True, "emailSend": True})
        self.assertIn("emailSend", current["enabledPermissions"])  # input untouched


    def test_paused_value_is_the_live_verified_merge_value(self):  # R58
        self.assertEqual(guard.PAUSED_PERMISSIONS, {
            "@type": "Merge", "enabledPermissions": {},
            "disabledPermissions": {"emailSend": True}})

    def test_only_shapes_the_server_accepts(self):  # R58: "Custom" is rejected
        for current in (INHERIT, {"@type": "Custom", "disabledPermissions": {"x": True}},
                        {"@type": "Merge"}, {"@type": "Replace"}, {}, None, "Inherit",
                        {"@type": "Merge", "enabledPermissions": [], "disabledPermissions": 3}):
            value = guard.paused_permissions(current)
            self.assertIn(value["@type"], ("Merge", "Replace"), current)
            self.assertEqual(value["disabledPermissions"].get("emailSend"), True, current)
            self.assertIsInstance(value["enabledPermissions"], dict, current)
            self.assertNotIn("emailSend", value["enabledPermissions"], current)

    def test_custom_current_gives_the_paused_value(self):
        current = {"@type": "Custom", "enabledPermissions": {"jmapEmailGet": True}}
        self.assertEqual(guard.paused_permissions(current), guard.PAUSED_PERMISSIONS)

    def test_replace_moves_email_send_to_disabled(self):  # R58
        current = {"@type": "Replace",
                   "enabledPermissions": {"emailSend": True, "authenticate": True},
                   "disabledPermissions": {}}
        self.assertEqual(guard.paused_permissions(current), {
            "@type": "Replace", "enabledPermissions": {"authenticate": True},
            "disabledPermissions": {"emailSend": True}})
        self.assertIn("emailSend", current["enabledPermissions"])  # input untouched


# ---- State, mail, pause and unpause ----

SMTP_PASSWORD = "fake-smtp-password-9f2a"
CUSTOM = {"@type": "Merge", "enabledPermissions": {"jmapEmailGet": True},
          "disabledPermissions": {"interactAi": True}}
LATER = NOW + timedelta(hours=2)


def empty_state():
    return {"cursor": None, "counters": {}, "paused": {}, "incidents": [], "runs": 0,
            "alerts": {}, "exempt_hits": {}, "failed_pauses": {}, "blocklists": {},
            "unpaused": {}, "mail_held_until": None, "ip_blocked": []}


def shown(error):
    """Everything an error would put on a terminal or in the journal."""
    return str(error) + repr(error) + "".join(
        traceback.format_exception(type(error), error, error.__traceback__))


class FakeSMTP:
    """An smtp_factory that records connections, logins and messages."""

    def __init__(self):
        self.connections = []
        self.logins = []
        self.sent = []
        self.connect_error = None
        self.login_error = None
        self.send_error = None

    def __call__(self, host, port, **kwargs):
        self.connections.append((host, port, kwargs))
        if self.connect_error:
            raise self.connect_error
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        self.logins.append((user, password))
        if self.login_error:
            raise self.login_error

    def send_message(self, message):
        if self.send_error:
            raise self.send_error
        self.sent.append(message)
        return {}


class StateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = pathlib.Path(directory.name)
        self.path = self.directory / "state.json"

    def names(self):
        return sorted(entry.name for entry in self.directory.iterdir())

    def test_missing_state_file_gives_the_defaults(self):
        self.assertEqual(guard.load_state(self.path), empty_state())
        first = guard.load_state(self.path)
        first["paused"]["a@client.invalid"] = {}
        first["incidents"].append({})
        self.assertEqual(guard.load_state(self.path), empty_state())  # nothing shared
        self.assertEqual(self.names(), [])  # loading writes nothing

    def test_missing_keys_in_an_existing_file_are_filled_in(self):
        self.path.write_text('{"cursor": "2026-11-25T12:00:00+00:00", "runs": 7}',
                             encoding="utf-8")
        expected = dict(empty_state(), cursor="2026-11-25T12:00:00+00:00", runs=7)
        self.assertEqual(guard.load_state(self.path), expected)

    def test_state_round_trip(self):
        lines = (queued(1, "a@client.invalid", ["x@freemail.invalid"]),
                 outcome("delivery.delivered", 1, "a@client.invalid", "x@freemail.invalid"))
        state = empty_state()
        state.update(cursor=NOW.isoformat(), runs=3, counters=counted(*lines),
                     exempt_hits={"admin@murzaktech.tech": "volume"},
                     failed_pauses={"c@client.invalid": "volume"},
                     blocklists={"zen.spamhaus.org": "clear"})
        state["paused"]["b@client.invalid"] = {
            "previous": CUSTOM, "reason": "café", "at": NOW.isoformat(),
            "account_id": "a1", "confirmed": False}
        guard.save_atomic(self.path, state)
        loaded = guard.load_state(self.path)
        self.assertEqual(loaded, state)
        guard.add_events(loaded["counters"], parse_all(lines))  # a re-read changes nothing
        self.assertEqual(loaded["counters"], state["counters"])
        self.assertEqual(self.names(), ["state.json"])

    def test_damaged_state_file_raises_and_is_left_alone(self):
        # Starting afresh would throw away the saved permissions of paused mailboxes.
        for content in (b"", b'{"paused": {"private@client.invalid": ', b"[]", b"null",
                        b'"private@client.invalid"', b"\xff\xfe"):
            self.path.write_bytes(content)
            with self.assertRaises(guard.GuardError) as caught:
                guard.load_state(self.path)
            self.assertIn("state.json", str(caught.exception))
            self.assertNotIn("private", str(caught.exception))
            self.assertEqual(self.path.read_bytes(), content)

    def test_unreadable_state_is_not_treated_as_missing(self):
        self.path.mkdir()
        with self.assertRaises(guard.GuardError):
            guard.load_state(self.path)

    def test_save_atomic_never_leaves_partial_file(self):
        guard.save_atomic(self.path, {"runs": 1})
        before = self.path.read_bytes()
        with unittest.mock.patch.object(guard.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                guard.save_atomic(self.path, {"runs": 2})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.names(), ["state.json"])  # no temp file left behind

    def test_save_atomic_keeps_the_old_file_when_the_object_cannot_be_written(self):
        guard.save_atomic(self.path, {"runs": 1})
        before = self.path.read_bytes()
        with self.assertRaises(TypeError):
            guard.save_atomic(self.path, {"runs": object()})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.names(), ["state.json"])

    def test_save_atomic_replaces_from_a_synced_temp_file_in_the_same_directory(self):
        steps = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(descriptor):
            steps.append("fsync")
            real_fsync(descriptor)

        def replace(source, target):
            source = pathlib.Path(source)
            steps.append(("replace", source.parent, source.name != self.path.name,
                          pathlib.Path(target), json.loads(source.read_bytes())))
            real_replace(source, target)

        with unittest.mock.patch.object(guard.os, "fsync", fsync), \
                unittest.mock.patch.object(guard.os, "replace", replace):
            guard.save_atomic(self.path, {"runs": 4})
        self.assertEqual(
            steps, ["fsync", ("replace", self.directory, True, self.path, {"runs": 4})])

    def test_save_atomic_sets_the_file_mode(self):
        status = self.directory / "status.json"
        real_chmod = os.chmod
        modes = []

        def chmod(path, mode):
            modes.append(mode)
            real_chmod(path, mode)

        with unittest.mock.patch.object(guard.os, "chmod", chmod):
            guard.save_atomic(self.path, {})
            guard.save_atomic(status, {}, mode=0o644)
        self.assertEqual(modes, [0o600, 0o644])
        if os.name == "posix":  # Windows has no POSIX modes
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(status.stat().st_mode), 0o644)


class SendMailTest(unittest.TestCase):
    def send(self, smtp, to=("a@client.invalid",)):
        guard.send_mail(make_config(smtp_port=2465), list(to), "Subject line",
                        "Body text\n", smtp_factory=smtp)

    def test_send_mail_logs_in_over_verified_tls(self):
        smtp = FakeSMTP()
        self.send(smtp, ["a@client.invalid", "b@client.invalid"])
        [(host, port, options)] = smtp.connections
        self.assertEqual((host, port), ("mail.platform.invalid", 2465))
        context = options["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertGreater(options["timeout"], 0)
        self.assertEqual(smtp.logins, [("alerts@platform.invalid", SMTP_PASSWORD)])
        [message] = smtp.sent
        self.assertEqual(message["From"], "alerts@murzaktech.tech")
        self.assertEqual(message["To"], "a@client.invalid, b@client.invalid")
        self.assertEqual(message["Subject"], "Subject line")
        self.assertTrue(message["Date"] and message["Message-ID"])
        self.assertEqual(message.get_content(), "Body text\n")
        self.assertNotIn(SMTP_PASSWORD, message.as_string())

    def test_send_mail_uses_smtp_over_tls_by_default(self):
        default = inspect.signature(guard.send_mail).parameters["smtp_factory"].default
        self.assertIs(default, smtplib.SMTP_SSL)

    def test_send_mail_failure_raises_without_the_password(self):
        echo = ("535 bad password " + SMTP_PASSWORD).encode()
        failures = (
            ("connect_error", ssl.SSLCertVerificationError("certificate verify failed")),
            ("connect_error", TimeoutError("timed out")),
            ("login_error", smtplib.SMTPAuthenticationError(535, echo)),
            ("login_error", UnicodeEncodeError(
                "ascii", SMTP_PASSWORD + "é", 0, 1, "ordinal not in range")),
            ("send_error", smtplib.SMTPRecipientsRefused({"a@client.invalid": (550, echo)})),
        )
        for attribute, failure in failures:
            smtp = FakeSMTP()
            setattr(smtp, attribute, failure)
            with self.assertRaises(guard.GuardError) as caught:
                self.send(smtp)
            error = caught.exception
            self.assertIn(type(failure).__name__, str(error))
            self.assertNotIn(SMTP_PASSWORD, shown(error))
            self.assertIsNone(error.__context__)


class SendMailsTest(unittest.TestCase):  # F3
    def mails(self, count):
        return [guard.Mail(["a%d@client.invalid" % n], "Subject %d" % n, "Body\n")
                for n in range(count)]

    def test_one_connection_and_one_sign_in_for_a_batch(self):
        smtp = FakeSMTP()
        self.assertEqual(guard.send_mails(make_config(), self.mails(3), smtp_factory=smtp),
                         [None, None, None])
        self.assertEqual((len(smtp.connections), len(smtp.logins), len(smtp.sent)), (1, 1, 3))
        self.assertEqual([m["To"] for m in smtp.sent],
                         ["a0@client.invalid", "a1@client.invalid", "a2@client.invalid"])

    def test_refused_sign_in_stops_the_batch(self):
        smtp = FakeSMTP()
        smtp.login_error = smtplib.SMTPAuthenticationError(535, SMTP_PASSWORD.encode())
        with self.assertRaises(guard.MailAuthError) as caught:
            guard.send_mails(make_config(), self.mails(3), smtp_factory=smtp)
        self.assertIsInstance(caught.exception, guard.GuardError)
        self.assertIn("SMTPAuthenticationError", str(caught.exception))
        self.assertNotIn(SMTP_PASSWORD, shown(caught.exception))
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual((len(smtp.logins), smtp.sent), (1, []))

    def test_other_connection_failure_is_not_a_refused_sign_in(self):
        smtp = FakeSMTP()
        smtp.connect_error = TimeoutError("timed out")
        with self.assertRaises(guard.GuardError) as caught:
            guard.send_mails(make_config(), self.mails(2), smtp_factory=smtp)
        self.assertNotIsInstance(caught.exception, guard.MailAuthError)

    def test_one_refused_message_does_not_stop_the_others(self):
        smtp = FakeSMTP()
        real = smtp.send_message

        def send_message(message):
            if message["To"] == "a1@client.invalid":
                raise smtplib.SMTPRecipientsRefused({"a1@client.invalid": (550, b"no")})
            return real(message)

        smtp.send_message = send_message
        results = guard.send_mails(make_config(), self.mails(3), smtp_factory=smtp)
        self.assertIsNone(results[0])
        self.assertIn("SMTPRecipientsRefused", results[1])
        self.assertIsNone(results[2])
        self.assertEqual(len(smtp.logins), 1)


class PauseTestCase(unittest.TestCase):
    ADDRESS = "shop@client.invalid"

    def setUp(self):
        self.fake = FakeStalwart([
            account("a1", self.ADDRESS, aliases={"0": {"name": "sales", "domainId": "c"}}),
            account("a2", "other@client.invalid", permissions=copy.deepcopy(CUSTOM)),
        ])
        self.cfg = make_config()
        self.api = guard.StalwartApi(self.cfg, opener=self.fake)
        self.smtp = FakeSMTP()
        self.mailer = functools.partial(guard.send_mails, smtp_factory=self.smtp)
        self.state = empty_state()

    def pause(self, address=ADDRESS, reason="250 external recipients in 60 min",
              now=NOW, **options):
        options.setdefault("mailer", self.mailer)
        return guard.pause(self.api, self.cfg, self.state, address, reason, now, **options)

    def permissions(self, ident="a1"):
        return self.fake.accounts[ident]["permissions"]

    def assert_untouched(self):
        self.assertEqual(self.state, empty_state())
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(self.smtp.sent, [])


class PauseTest(PauseTestCase):
    def test_pause_saves_previous_permissions_and_notifies_mailbox(self):
        self.assertIs(self.pause("Shop@Client.INVALID "), True)
        self.assertEqual(self.state["paused"], {self.ADDRESS: {
            "previous": INHERIT, "reason": "250 external recipients in 60 min",
            "at": NOW.isoformat(), "account_id": "a1", "confirmed": True,
            "created_at": "2026-11-01T10:00:00Z"}})
        self.assertEqual(self.permissions(), guard.paused_permissions(INHERIT))
        [incident] = self.state["incidents"]
        self.assertTrue(incident["id"])
        self.assertEqual(incident, {
            "id": incident["id"], "type": "pause", "address": self.ADDRESS,
            "reason": "250 external recipients in 60 min", "opened": NOW.isoformat(),
            "alerted": None, "closed": None})
        [message] = self.smtp.sent
        self.assertEqual(message["To"], self.ADDRESS)
        self.assertEqual(message["Subject"], "Sending from your mailbox has been paused")

    def test_pause_keeps_the_accounts_other_custom_permissions(self):
        self.assertTrue(self.pause("other@client.invalid"))
        self.assertEqual(self.permissions("a2"), guard.paused_permissions(CUSTOM))
        self.assertEqual(
            self.state["paused"]["other@client.invalid"]["previous"], CUSTOM)

    def test_pause_notice_says_what_happened_without_thresholds(self):
        self.assertEqual(guard.PAUSE_NOTICE_SUBJECT,
                         "Sending from your mailbox has been paused")
        self.pause(reason="12 of 30 delivery attempts failed permanently in 60 min")
        body = " ".join(self.smtp.sent[0].get_content().split()).lower()
        for wanted in ("sending", "paused", "unusual activity", "receiving",
                       "still works", "support@murzaktech.tech"):
            self.assertIn(wanted, body)
        self.assertFalse([char for char in body if char.isdigit()], body)
        for hidden in ("bounce", "delivery attempts", "threshold", "recipient"):
            self.assertNotIn(hidden, body)

    def test_each_incident_has_its_own_id(self):
        self.pause()
        self.pause("other@client.invalid")
        first, second = self.state["incidents"]
        self.assertNotEqual(first["id"], second["id"])

    def test_already_paused_sender_is_not_paused_again(self):
        self.assertTrue(self.pause())
        before = copy.deepcopy(self.state)
        self.assertIs(self.pause("SHOP@client.invalid", reason="again", now=LATER), False)
        self.assertEqual(self.state, before)
        self.assertEqual(len(self.fake.calls("x:Account/set")), 1)
        self.assertEqual(len(self.smtp.sent), 1)

    def test_second_alias_of_a_paused_account_is_not_paused_again(self):
        self.assertTrue(self.pause())
        # Even if sending was switched back on by hand: the first record stands.
        self.fake.accounts["a1"]["permissions"] = dict(INHERIT)
        before = copy.deepcopy(self.state)
        self.assertIs(self.pause("sales@client.invalid"), False)
        self.assertEqual(self.state, before)
        self.assertEqual(len(self.smtp.sent), 1)

    def test_sending_already_disabled_without_a_record_records_nothing(self):
        for current in (
            guard.paused_permissions(INHERIT),
            guard.paused_permissions(CUSTOM),
            {"@type": "Merge", "disabledPermissions": {"emailSend": True}},
        ):
            self.fake.accounts["a1"]["permissions"] = current
            self.assertIs(self.pause(persist=self.fail), False)
            self.assert_untouched()

    def test_a_paused_value_without_a_disabled_map_is_recognised(self):
        # The live probe may find that the lever is a list of enabled permissions.
        value = {"@type": "Replace", "enabledPermissions": {"authenticate": True}}
        with unittest.mock.patch.object(guard, "PAUSED_PERMISSIONS", value):
            self.fake.accounts["a1"]["permissions"] = copy.deepcopy(value)
            self.assertIs(self.pause(), False)
            self.assert_untouched()

    def test_live_merge_pause_value_counts_as_already_disabled(self):  # R58
        for value in (copy.deepcopy(guard.PAUSED_PERMISSIONS),
                      {"@type": "Merge", "enabledPermissions": {"jmapEmailGet": True},
                       "disabledPermissions": {"emailSend": True, "interactAi": True}}):
            self.fake.accounts["a1"]["permissions"] = value
            self.assertIs(self.pause(), False)
            self.assert_untouched()

    def test_permissions_that_leave_sending_on_are_paused(self):
        current = {"@type": "Merge", "disabledPermissions": {"emailSend": False}}
        self.fake.accounts["a1"]["permissions"] = current
        self.assertTrue(self.pause())
        self.assertEqual(self.state["paused"][self.ADDRESS]["previous"], current)

    def test_state_is_persisted_before_permissions_change(self):
        saved = []

        def persist():
            saved.append((copy.deepcopy(self.state), copy.deepcopy(self.permissions())))

        self.assertTrue(self.pause(persist=persist))
        state, server = saved[0]
        self.assertEqual(state["paused"][self.ADDRESS]["previous"], INHERIT)
        self.assertIs(state["paused"][self.ADDRESS]["confirmed"], False)
        self.assertEqual(server, INHERIT)  # not changed yet
        state, server = saved[-1]  # and the incident is saved once the pause holds
        self.assertEqual(state, self.state)
        self.assertEqual(len(state["incidents"]), 1)
        self.assertIs(state["paused"][self.ADDRESS]["confirmed"], True)
        self.assertEqual(server, guard.paused_permissions(INHERIT))

    def test_nothing_changes_when_the_state_cannot_be_saved(self):
        def persist():
            raise OSError("disk full")

        with self.assertRaises(OSError):
            self.pause(persist=persist)
        self.assert_untouched()

    def test_the_mailbox_is_still_told_when_the_incident_cannot_be_saved(self):
        calls = []

        def persist():
            calls.append(None)
            if len(calls) > 1:
                raise OSError("disk full")

        with self.assertRaises(OSError):
            self.pause(persist=persist)
        self.assertIn(self.ADDRESS, self.state["paused"])  # the pause holds
        self.assertEqual(len(self.state["incidents"]), 1)
        self.assertEqual(len(self.smtp.sent), 1)

    def test_failed_permission_change_removes_the_record_and_reraises(self):
        self.fake.ignore_updates = True
        saved = []
        with self.assertRaises(guard.StalwartError):
            self.pause(persist=lambda: saved.append(copy.deepcopy(self.state)))
        self.assertEqual(self.state, empty_state())
        self.assertEqual(len(saved), 2)
        self.assertIn(self.ADDRESS, saved[0]["paused"])
        self.assertEqual(saved[1], empty_state())
        self.assertEqual(self.smtp.sent, [])

    def test_failed_permission_change_without_persist(self):
        self.fake.ignore_updates = True
        with self.assertRaises(guard.StalwartError):
            self.pause()
        self.assertEqual(self.state, empty_state())

    def test_notice_failure_does_not_fail_or_undo_the_pause(self):
        def broken(*args):
            raise RuntimeError("mailer broke with " + SMTP_PASSWORD)

        self.smtp.login_error = smtplib.SMTPAuthenticationError(
            535, SMTP_PASSWORD.encode())
        for address, mailer in ((self.ADDRESS, self.mailer),
                                ("other@client.invalid", broken)):
            self.state["mail_held_until"] = None  # so the broken mailer is tried too
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertTrue(self.pause(address, mailer=mailer))
            self.assertIn(address, self.state["paused"])
            self.assertIn("notice", err.getvalue())
            self.assertIn(address, err.getvalue())
            self.assertNotIn(SMTP_PASSWORD, out.getvalue() + err.getvalue())
        self.assertEqual(self.permissions(), guard.paused_permissions(INHERIT))
        self.assertEqual(len(self.state["incidents"]), 2)

    def test_refused_notice_sign_in_holds_back_mail_and_later_notices_obey_it(self):  # F3
        self.smtp.login_error = smtplib.SMTPAuthenticationError(535, b"no")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.pause())
        self.assertEqual(self.state["mail_held_until"], (NOW + timedelta(hours=1)).isoformat())
        self.smtp.login_error = None
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertTrue(self.pause("other@client.invalid",
                                       now=NOW + timedelta(minutes=30)))
        self.assertEqual(len(self.smtp.logins), 1)  # no second sign-in in the hour
        self.assertIn("held back", err.getvalue())
        self.assertIn("other@client.invalid", self.state["paused"])

    def test_state_holds_no_secrets(self):
        self.pause()
        text = json.dumps(self.state)
        for secret in (API_KEY, SMTP_PASSWORD):
            self.assertNotIn(secret, text)

    def assert_protected(self, address):
        with self.assertRaises(guard.ProtectedAccount) as caught:
            self.pause(address, persist=self.fail)
        self.assertIsInstance(caught.exception, guard.GuardError)
        self.assert_untouched()

    def test_exempt_address_is_protected(self):
        self.cfg = make_config(exempt=frozenset({"news@client.invalid"}))
        for address in sorted(PLATFORM_SENDERS) + ["News@Client.invalid"]:
            self.assert_protected(address)

    def test_account_whose_primary_address_is_exempt_is_protected(self):
        self.fake.domains["p"] = "murzaktech.tech"
        self.fake.accounts["a3"] = account(
            "a3", "Admin@MurzakTech.tech", domainId="p",
            aliases={"0": {"name": "boss", "domainId": "c"}})
        self.assert_protected("boss@client.invalid")

    def test_account_with_an_exempt_alias_is_protected(self):
        self.fake.domains["p"] = "murzaktech.tech"
        for aliases in ({"0": {"name": "postmaster", "domainId": "p"}},
                        ["Alerts@murzaktech.tech"]):
            self.fake.accounts["a1"]["aliases"] = aliases
            self.assert_protected(self.ADDRESS)

    def test_admin_account_is_protected(self):
        self.fake.accounts["a1"]["roles"] = {"@type": "Admin"}
        self.assert_protected(self.ADDRESS)
        self.assert_protected("sales@client.invalid")

    def test_unknown_mailbox_raises(self):
        with self.assertRaises(guard.GuardError) as caught:
            self.pause("nobody@client.invalid")
        self.assertNotIsInstance(caught.exception, guard.ProtectedAccount)
        self.assert_untouched()

    def test_unreadable_permissions_are_never_saved_as_previous(self):
        for current in (None, {}, "Inherit"):
            self.fake.accounts["a1"]["permissions"] = current
            with self.assertRaises(guard.GuardError):
                self.pause()
            self.assert_untouched()


class UnpauseTest(PauseTestCase):
    def unpause(self, address=PauseTestCase.ADDRESS, actor="owner"):
        return guard.unpause(self.api, self.state, address, actor, LATER)

    def test_unpause_restores_saved_permissions_exactly(self):
        for address, ident, previous in (
            (self.ADDRESS, "a1", INHERIT),
            ("other@client.invalid", "a2", CUSTOM),
        ):
            self.pause(address)
            self.assertNotEqual(self.permissions(ident), previous)
            self.assertIs(self.unpause(address.upper() + " "), True)
            self.assertEqual(self.permissions(ident), previous)
            self.assertEqual(self.fake.calls("x:Account/set")[-1],
                             {"update": {ident: {"permissions": previous}}})
            self.assertNotIn(address, self.state["paused"])
        for incident in self.state["incidents"]:
            self.assertEqual(incident["closed"], LATER.isoformat())
            self.assertEqual(incident["closed_by"], "owner")
        self.assertEqual(len(self.smtp.sent), 2)  # the two pause notices only

    def test_unpause_works_from_a_reloaded_state(self):
        self.pause("other@client.invalid")
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "state.json"
            guard.save_atomic(path, self.state)
            self.state = guard.load_state(path)
        self.unpause("other@client.invalid")
        self.assertEqual(self.permissions("a2"), CUSTOM)
        self.assertEqual(self.state["paused"], {})

    def test_unpause_unknown_address_raises(self):
        self.pause()
        before = copy.deepcopy(self.state)
        with self.assertRaises(guard.GuardError):
            self.unpause("other@client.invalid")
        self.assertEqual(self.state, before)
        self.assertEqual(len(self.fake.calls("x:Account/set")), 1)

    def test_failed_unpause_keeps_the_record_and_the_open_incident(self):
        self.pause()
        before = copy.deepcopy(self.state)
        self.fake.ignore_updates = True
        with self.assertRaises(guard.StalwartError):
            self.unpause()
        self.assertEqual(self.state, before)

    def test_unpause_closes_only_the_open_incident_of_that_address(self):
        self.pause()
        self.unpause(actor="first")
        self.pause(now=LATER)
        self.pause("other@client.invalid")
        self.unpause(actor="second")
        first, second, other = self.state["incidents"]
        self.assertEqual(first["closed_by"], "first")
        self.assertEqual(second["closed_by"], "second")
        self.assertIsNone(other["closed"])
        self.assertNotIn("closed_by", other)


class RecoveryTestCase(PauseTestCase):
    def break_calls(self, broken):
        """A call for which broken(name, args) is true gets no usable answer.

        The server still acts on it: an update is applied before its answer is lost.
        """
        real = self.fake.answer

        def answer(name, args):
            result = real(name, args)
            return {} if broken(name, args) else result

        self.fake.answer = answer
        return lambda: setattr(self.fake, "answer", real)  # mends the server

    def lose_the_read_back(self):
        """The first x:Account/get after an update fails; later ones work."""
        seen = []

        def broken(name, args):
            if name == "x:Account/set":
                seen.append("set")
            elif name == "x:Account/get" and seen == ["set"]:
                seen.append("lost")
                return True
            return False

        return self.break_calls(broken)

    def lose_everything_after_the_update(self):
        updated = []

        def broken(name, args):
            if name == "x:Account/set":
                updated.append(name)
            return bool(updated)

        return self.break_calls(broken)

    def unconfirmed(self, previous=INHERIT, address=PauseTestCase.ADDRESS, ident="a1"):
        """The record a pause leaves when it is cut off before the change is verified."""
        self.state["paused"][address] = {
            "previous": copy.deepcopy(previous), "reason": "first reason",
            "at": NOW.isoformat(), "account_id": ident, "confirmed": False}

    def recreate(self, ident="a9"):
        del self.fake.accounts["a1"]
        self.fake.accounts[ident] = account(ident, self.ADDRESS)

    def open_incidents(self):
        return [i for i in self.state["incidents"] if i["closed"] is None]


class FailedPauseTest(RecoveryTestCase):
    def assert_rolled_back(self, saved):
        self.assertEqual(self.permissions(), INHERIT)
        self.assertEqual(self.state, empty_state())
        self.assertEqual(saved[-1], empty_state())
        self.assertEqual(self.smtp.sent, [])

    def fail_a_pause(self):
        saved = []
        with self.assertRaises(guard.StalwartError) as caught:
            self.pause(persist=lambda: saved.append(copy.deepcopy(self.state)))
        return saved, caught.exception

    def test_failed_read_back_restores_previous_and_removes_the_record(self):
        self.lose_the_read_back()
        saved, error = self.fail_a_pause()
        self.assertIn("no list", str(error))  # the first failure is the one raised
        self.assert_rolled_back(saved)
        self.assertEqual(len(self.fake.calls("x:Account/set")), 2)  # pause, restore

    def test_lost_update_answer_restores_previous(self):
        lost = []

        def broken(name, args):
            if name == "x:Account/set" and not lost:
                lost.append(name)
                return True
            return False

        self.break_calls(broken)
        saved, error = self.fail_a_pause()
        self.assertIn("not reported as updated", str(error))
        self.assert_rolled_back(saved)

    def test_mismatching_read_back_restores_previous(self):
        real = self.fake.answer

        def answer(name, args):
            result = real(name, args)
            if name == "x:Account/set" and self.permissions() != INHERIT:
                self.permissions()["serverAddition"] = "x"
            return result

        self.fake.answer = answer
        saved, error = self.fail_a_pause()
        self.assertIn("different permissions", str(error))
        self.assert_rolled_back(saved)

    def test_an_unchanged_account_needs_no_restore(self):
        self.fake.ignore_updates = True
        saved, _ = self.fail_a_pause()
        self.assert_rolled_back(saved)
        self.assertEqual(len(self.fake.calls("x:Account/set")), 1)

    def assert_kept(self, saved):
        self.assertEqual(self.state["paused"], {self.ADDRESS: {
            "previous": INHERIT, "reason": "250 external recipients in 60 min",
            "at": NOW.isoformat(), "account_id": "a1", "confirmed": False,
            "created_at": "2026-11-01T10:00:00Z"}})
        [incident] = self.state["incidents"]
        self.assertEqual(incident, {
            "id": incident["id"], "type": "pause", "address": self.ADDRESS,
            "reason": "250 external recipients in 60 min", "opened": NOW.isoformat(),
            "alerted": None, "closed": None})
        self.assertEqual(saved[-1], self.state)
        self.assertEqual(self.smtp.sent, [])

    def test_record_is_kept_when_the_account_cannot_be_confirmed(self):
        self.lose_everything_after_the_update()
        saved, _ = self.fail_a_pause()
        self.assert_kept(saved)

    def test_record_is_kept_when_previous_cannot_be_restored(self):
        updates = []
        self.lose_the_read_back()
        real = self.fake.answer

        def answer(name, args):
            if name == "x:Account/set":
                updates.append(name)
                self.fake.ignore_updates = len(updates) > 1  # the restore does nothing
            return real(name, args)

        self.fake.answer = answer
        saved, _ = self.fail_a_pause()
        self.assert_kept(saved)
        self.assertEqual(self.permissions(), guard.paused_permissions(INHERIT))

    def test_an_interrupted_update_is_rolled_back_too(self):
        real = self.api.set_permissions
        calls = []

        def interrupted(account_id, value):
            real(account_id, value)
            calls.append(value)
            if len(calls) == 1:
                raise KeyboardInterrupt

        saved = []
        with unittest.mock.patch.object(self.api, "set_permissions", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.pause(persist=lambda: saved.append(copy.deepcopy(self.state)))
        self.assert_rolled_back(saved)


class UnconfirmedRecordTest(RecoveryTestCase):
    def assert_confirmed(self, previous):
        record = dict(self.state["paused"][self.ADDRESS])
        # absent on a record made before createdAt was stored (R61)
        self.assertIn(record.pop("created_at", None), (None, "2026-11-01T10:00:00Z"))
        self.assertEqual(record, {
            "previous": previous, "reason": "first reason", "at": NOW.isoformat(),
            "account_id": "a1", "confirmed": True})
        self.assertEqual(self.permissions(), guard.paused_permissions(previous))
        [incident] = self.open_incidents()
        self.assertEqual(incident["address"], self.ADDRESS)
        [message] = self.smtp.sent
        self.assertEqual(message["To"], self.ADDRESS)

    def test_unconfirmed_record_is_paused_again(self):
        self.unconfirmed()  # cut off before the account changed: it can still send
        saved = []
        self.assertIs(self.pause(
            reason="later reason", now=LATER,
            persist=lambda: saved.append(copy.deepcopy(self.state))), True)
        self.assert_confirmed(INHERIT)
        self.assertFalse(saved[0]["paused"][self.ADDRESS]["confirmed"])
        self.assertEqual(saved[-1], self.state)

    def test_saved_previous_is_never_overwritten(self):
        # Cut off after the change: the account already holds the paused value.
        self.unconfirmed(previous=CUSTOM)
        self.fake.accounts["a1"]["permissions"] = guard.paused_permissions(CUSTOM)
        self.assertTrue(self.pause(now=LATER))
        self.assert_confirmed(CUSTOM)

    def test_state_saved_before_the_change_is_enough_to_finish_the_pause(self):
        saved = []
        self.pause(persist=lambda: saved.append(copy.deepcopy(self.state)))
        self.state = saved[0]  # as if the process died there
        self.fake.accounts["a1"]["permissions"] = dict(INHERIT)
        self.smtp.sent.clear()
        self.assertTrue(self.pause())
        self.assertTrue(self.state["paused"][self.ADDRESS]["confirmed"])
        self.assertEqual(self.permissions(), guard.paused_permissions(INHERIT))

    def test_a_failed_retry_rolls_back_to_the_originally_saved_previous(self):
        self.unconfirmed(previous=CUSTOM)
        self.fake.accounts["a1"]["permissions"] = guard.paused_permissions(CUSTOM)
        self.lose_the_read_back()
        with self.assertRaises(guard.StalwartError):
            self.pause(now=LATER)
        self.assertEqual(self.permissions(), CUSTOM)
        self.assertEqual(self.state["paused"], {})

    def test_unconfirmed_record_is_retried_through_another_alias(self):
        self.unconfirmed()
        self.assertTrue(self.pause("sales@client.invalid", now=LATER))
        self.assertEqual(list(self.state["paused"]), [self.ADDRESS])
        self.assert_confirmed(INHERIT)

    def test_retry_after_a_kept_failure_reuses_its_incident(self):
        mend = self.lose_everything_after_the_update()
        with self.assertRaises(guard.StalwartError):
            self.pause(reason="first reason")
        [incident] = copy.deepcopy(self.state["incidents"])
        mend()
        self.assertTrue(self.pause(now=LATER))
        self.assert_confirmed(INHERIT)
        self.assertEqual(self.state["incidents"], [incident])

    def test_retry_that_is_rolled_back_closes_the_incident(self):
        mend = self.lose_everything_after_the_update()
        with self.assertRaises(guard.StalwartError):
            self.pause()
        mend()
        self.fake.accounts["a1"]["permissions"] = dict(INHERIT)
        self.fake.ignore_updates = True
        with self.assertRaises(guard.StalwartError):
            self.pause(now=LATER)
        self.assertEqual(self.state["paused"], {})
        [incident] = self.state["incidents"]
        self.assertEqual(incident["closed"], LATER.isoformat())
        self.assertEqual(incident["closed_by"], "mail-guard")

    def test_retry_keeps_the_record_when_the_state_cannot_be_saved(self):
        def persist():
            raise OSError("disk full")

        self.unconfirmed()
        before = copy.deepcopy(self.state)
        with self.assertRaises(OSError):
            self.pause(persist=persist)
        self.assertEqual(self.state, before)
        self.assertEqual(self.fake.calls("x:Account/set"), [])

    def test_unconfirmed_record_of_a_now_protected_account_is_not_applied(self):
        self.unconfirmed()
        self.fake.accounts["a1"]["roles"] = {"@type": "Admin"}
        before = copy.deepcopy(self.state)
        with self.assertRaises(guard.ProtectedAccount):
            self.pause()
        self.assertEqual(self.state, before)
        self.assertEqual(self.fake.calls("x:Account/set"), [])

    def test_confirmed_record_is_left_alone_after_a_person_re_enables_sending(self):
        self.pause()
        self.fake.accounts["a1"]["permissions"] = dict(INHERIT)
        before = copy.deepcopy(self.state)
        self.assertIs(self.pause(now=LATER, persist=self.fail), False)
        self.assertEqual(self.state, before)
        self.assertEqual(self.permissions(), INHERIT)
        self.assertEqual(len(self.fake.calls("x:Account/set")), 1)

    def test_unconfirmed_record_can_be_unpaused(self):
        self.unconfirmed(previous=CUSTOM)
        self.fake.accounts["a1"]["permissions"] = guard.paused_permissions(CUSTOM)
        guard.unpause(self.api, self.state, self.ADDRESS, "owner", LATER)
        self.assertEqual(self.permissions(), CUSTOM)
        self.assertEqual(self.state["paused"], {})


class StaleRecordTest(RecoveryTestCase):
    def assert_closed_by_guard(self, incident):
        self.assertEqual(incident["closed"], LATER.isoformat())
        self.assertEqual(incident["closed_by"], "mail-guard")

    def test_recreated_mailbox_is_paused_and_the_stale_incident_closed(self):
        self.pause()
        self.recreate()
        self.assertTrue(self.pause(now=LATER))
        self.assertEqual(self.state["paused"][self.ADDRESS]["account_id"], "a9")
        self.assertEqual(self.permissions("a9"), guard.paused_permissions(INHERIT))
        old, new = self.state["incidents"]
        self.assert_closed_by_guard(old)
        self.assertIsNone(new["closed"])
        self.assertEqual(len(self.smtp.sent), 2)

    def test_stale_unconfirmed_record_does_not_lend_its_previous(self):
        self.unconfirmed(previous=CUSTOM)
        self.recreate()
        self.assertTrue(self.pause(now=LATER))
        self.assertEqual(self.state["paused"][self.ADDRESS]["previous"], INHERIT)

    def move_alias(self):
        """sales@ leaves a1, which still exists, and becomes an alias of a2."""
        self.fake.accounts["a1"]["aliases"] = {}
        self.fake.accounts["a2"]["aliases"] = {"0": {"name": "sales", "domainId": "c"}}

    def assert_record_left_alone(self):
        before = copy.deepcopy(self.state)
        servers = copy.deepcopy(self.fake.accounts)
        updates, mails = len(self.fake.calls("x:Account/set")), len(self.smtp.sent)
        self.assertIs(self.pause("sales@client.invalid", reason="again", now=LATER,
                                 persist=self.fail), False)
        self.assertEqual(self.state, before)
        self.assertEqual(self.fake.accounts, servers)
        self.assertEqual(len(self.fake.calls("x:Account/set")), updates)
        self.assertEqual(len(self.smtp.sent), mails)

    def test_alias_moved_to_another_account_keeps_the_record(self):
        self.pause("sales@client.invalid")
        self.move_alias()
        self.assert_record_left_alone()
        # The saved permissions still bring the first account back.
        guard.unpause(self.api, self.state, "sales@client.invalid", "owner", LATER)
        self.assertEqual(self.permissions("a1"), INHERIT)
        self.assertEqual(self.permissions("a2"), CUSTOM)

    def test_unconfirmed_record_of_a_moved_alias_is_left_alone(self):
        self.unconfirmed(address="sales@client.invalid")
        self.move_alias()
        self.assert_record_left_alone()

    def test_record_stands_while_its_account_exists(self):
        self.pause("sales@client.invalid")
        self.fake.accounts["a1"]["aliases"] = {}  # the address is nobody's now
        self.assert_record_left_alone()

    def test_unconfirmed_record_of_a_removed_alias_is_left_alone(self):
        self.unconfirmed(address="sales@client.invalid")
        self.fake.accounts["a1"]["aliases"] = {}
        self.assert_record_left_alone()

    def test_record_is_kept_when_its_account_cannot_be_looked_up(self):
        self.pause()
        self.recreate()
        real = self.fake.answer
        self.fake.answer = lambda name, args: (
            {} if args.get("ids") == ["a1"] else real(name, args))
        before = copy.deepcopy(self.state)
        with self.assertRaises(guard.StalwartError):
            self.pause(now=LATER, persist=self.fail)
        self.assertEqual(self.state, before)
        self.assertEqual(self.fake.accounts["a9"]["permissions"], INHERIT)

    def test_an_account_read_without_an_id_does_not_make_the_record_stale(self):
        self.pause()
        del self.fake.accounts["a1"]["id"]
        before = copy.deepcopy(self.state)
        with self.assertRaises(guard.GuardError):
            self.pause(now=LATER)
        self.assertEqual(self.state, before)

    def test_deleted_mailbox_loses_its_record_and_is_reported_unknown(self):
        self.pause()
        del self.fake.accounts["a1"]
        saved = []
        with self.assertRaises(guard.GuardError):
            self.pause(now=LATER,
                       persist=lambda: saved.append(copy.deepcopy(self.state)))
        self.assertEqual(self.state["paused"], {})
        self.assert_closed_by_guard(self.state["incidents"][0])
        self.assertEqual(saved, [self.state])

    def test_stale_record_is_cleared_even_when_the_new_account_is_protected(self):
        self.pause()
        self.recreate()
        self.fake.accounts["a9"]["roles"] = {"@type": "Admin"}
        saved = []
        with self.assertRaises(guard.ProtectedAccount):
            self.pause(now=LATER,
                       persist=lambda: saved.append(copy.deepcopy(self.state)))
        self.assertEqual(self.state["paused"], {})
        self.assertEqual(saved, [self.state])
        self.assertEqual(self.permissions("a9"), INHERIT)

    def test_unpause_of_a_deleted_account_clears_the_record(self):
        self.pause()
        del self.fake.accounts["a1"]
        self.assertIs(
            guard.unpause(self.api, self.state, self.ADDRESS, "owner", LATER), False)
        self.assertEqual(self.state["paused"], {})
        [incident] = self.state["incidents"]
        self.assertEqual(incident["closed"], LATER.isoformat())
        self.assertEqual(incident["closed_by"], "owner")
        self.assertEqual(len(self.fake.calls("x:Account/set")), 1)  # the pause only

    def test_unpause_after_a_recreate_leaves_the_new_account_alone(self):
        self.pause()
        self.recreate()
        self.fake.accounts["a9"]["permissions"] = copy.deepcopy(CUSTOM)
        guard.unpause(self.api, self.state, self.ADDRESS, "owner", LATER)
        self.assertEqual(self.permissions("a9"), CUSTOM)
        self.assertEqual(self.state["paused"], {})

    def test_a_failed_lookup_is_not_taken_for_a_missing_account(self):
        self.pause()
        before = copy.deepcopy(self.state)
        # Neither returned nor reported missing.
        for answer in ({}, {"list": []}, {"list": [], "notFound": []}):
            self.fake.answer = lambda name, args, answer=answer: answer
            with self.assertRaises(guard.StalwartError):
                guard.unpause(self.api, self.state, self.ADDRESS, "owner", LATER)
            with self.assertRaises(guard.StalwartError):
                self.pause(now=LATER)
            self.assertEqual(self.state, before)


class ReusedIdTest(RecoveryTestCase):
    """R61: a record's account id may come back for a different, newer account."""

    ORIGINAL = "2026-11-01T10:00:00Z"  # the createdAt account() gives
    NEWER = "2026-11-20T09:00:00Z"

    def reuse_id(self, address=PauseTestCase.ADDRESS):
        """a1 was deleted and its id given to a new customer's mailbox."""
        self.fake.accounts["a1"] = account("a1", address, createdAt=self.NEWER,
                                           permissions=copy.deepcopy(CUSTOM))

    def record(self, confirmed, address=PauseTestCase.ADDRESS, created_at=ORIGINAL):
        self.state["paused"][address] = {
            "previous": dict(INHERIT), "reason": "first reason", "at": NOW.isoformat(),
            "account_id": "a1", "confirmed": confirmed, "created_at": created_at}
        guard._ensure_incident(self.state, address, "first reason", NOW)

    def test_new_record_stores_created_at(self):
        self.assertTrue(self.pause())
        self.assertEqual(self.state["paused"][self.ADDRESS]["created_at"], self.ORIGINAL)

    def test_retry_never_touches_an_account_that_reused_the_id(self):
        self.record(confirmed=False, address="sales@client.invalid")
        self.reuse_id("newcustomer@client.invalid")
        self.assertIs(guard.retry_pause(self.api, self.cfg, self.state,
                                        "sales@client.invalid", NOW, mailer=self.mailer), False)
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(self.permissions(), CUSTOM)
        self.assertEqual(self.state["paused"], {})
        self.assertEqual(self.open_incidents(), [])
        self.assertEqual(self.smtp.sent, [])

    def test_retry_of_an_old_record_without_created_at_still_applies(self):
        self.unconfirmed()
        self.assertIs(guard.retry_pause(self.api, self.cfg, self.state, self.ADDRESS, NOW,
                                        mailer=self.mailer), True)
        self.assertEqual(self.permissions(), guard.paused_permissions(INHERIT))

    def test_pause_treats_a_reused_id_record_as_gone(self):
        self.record(confirmed=True)
        self.reuse_id()  # same address, same id, newer mailbox
        self.assertIs(self.pause(), True)
        record = self.state["paused"][self.ADDRESS]
        self.assertEqual(record["previous"], CUSTOM)  # the new account's own permissions
        self.assertEqual(record["created_at"], self.NEWER)
        self.assertEqual(self.permissions(), guard.paused_permissions(CUSTOM))
        [incident] = self.open_incidents()
        self.assertEqual(incident["reason"], "250 external recipients in 60 min")

    def test_unconfirmed_record_is_not_reapplied_to_a_reused_id(self):
        self.record(confirmed=False, address="sales@client.invalid")
        self.reuse_id()
        self.assertIs(self.pause(), True)
        self.assertNotIn("sales@client.invalid", self.state["paused"])
        self.assertEqual(self.state["paused"][self.ADDRESS]["previous"], CUSTOM)

    def test_moved_address_record_whose_id_was_reused_is_closed(self):
        self.record(confirmed=True)
        self.reuse_id("newcustomer@client.invalid")
        self.fake.accounts["a7"] = account("a7", self.ADDRESS)
        self.assertIs(self.pause(), True)  # the address's current holder is paused
        self.assertEqual(self.state["paused"][self.ADDRESS]["account_id"], "a7")
        self.assertEqual(self.permissions(), CUSTOM)  # a1 untouched

    def test_unpause_never_restores_onto_a_reused_id(self):
        self.record(confirmed=True)
        self.reuse_id("newcustomer@client.invalid")
        self.assertIs(guard.unpause(self.api, self.state, self.ADDRESS, "alice", NOW), False)
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(self.permissions(), CUSTOM)
        self.assertEqual(self.state["paused"], {})

    def test_unpause_of_a_deleted_account_says_nothing_was_restored(self):  # F2
        self.record(confirmed=True)
        del self.fake.accounts["a1"]
        self.assertIs(guard.unpause(self.api, self.state, self.ADDRESS, "alice", NOW), False)
        self.assertEqual(self.state["paused"], {})
        self.assertEqual(self.open_incidents(), [])

    # F2: createdAt is compared as an instant; a missing or unreadable one is no
    # evidence of a different account.
    SAME_INSTANTS = ("2026-11-01T10:00:00.000Z", "2026-11-01T10:00:00+00:00",
                     "2026-11-01T13:00:00+03:00", "2026-11-01T10:00:00")

    def test_same_instant_written_differently_is_the_same_account(self):
        for written in self.SAME_INSTANTS:
            self.state = empty_state()
            self.fake.accounts["a1"]["createdAt"] = written
            self.fake.accounts["a1"]["permissions"] = guard.paused_permissions(INHERIT)
            self.record(confirmed=True)
            self.assertIs(self.pause(), False, written)  # still paused: not forgotten
            self.assertIn(self.ADDRESS, self.state["paused"])
            self.assertIs(guard.unpause(self.api, self.state, self.ADDRESS, "alice", NOW),
                          True, written)
            self.assertEqual(self.permissions(), INHERIT)

    def test_missing_or_unreadable_created_at_is_the_same_account(self):
        for saved, found in ((self.ORIGINAL, None), (self.ORIGINAL, "yesterday"),
                             (self.ORIGINAL, 12345), ("garbled", self.NEWER),
                             (None, self.NEWER)):
            self.state = empty_state()
            self.fake.accounts["a1"] = account("a1", self.ADDRESS, createdAt=found,
                                               permissions=guard.paused_permissions(INHERIT))
            self.record(confirmed=True, created_at=saved)
            self.assertIs(self.pause(), False, (saved, found))
            self.assertIs(guard.unpause(self.api, self.state, self.ADDRESS, "alice", NOW),
                          True, (saved, found))
            self.assertEqual(self.permissions(), INHERIT)

    def test_retry_applies_when_created_at_is_written_differently(self):
        self.fake.accounts["a1"]["createdAt"] = self.SAME_INSTANTS[0]
        self.record(confirmed=False)
        self.assertIs(guard.retry_pause(self.api, self.cfg, self.state, self.ADDRESS, NOW,
                                        mailer=self.mailer), True)
        self.assertEqual(self.permissions(), guard.paused_permissions(INHERIT))


REVERSED_IP = "78.217.124.187"  # 187.124.217.78
IP_QUERIES = {name: "%s.%s" % (REVERSED_IP, name) for name in (
    "zen.spamhaus.org", "b.barracudacentral.org", "bl.spamcop.net",
    "dnsbl-1.uceprotect.net")}
ALL_QUERIES = dict(IP_QUERIES, **{"dbl.spamhaus.org": "murzaktech.tech.dbl.spamhaus.org"})


def no_such_name():
    return socket.gaierror(socket.EAI_NONAME, "Name or service not known")


class FakeDns:
    """gethostbyname_ex from a table of query -> addresses or an error to raise.

    A name that is not in the table does not exist.
    """

    def __init__(self, table=None):
        self.table = table or {}
        self.queries = []

    def __call__(self, name):
        self.queries.append(name)
        answer = self.table.get(name, no_such_name())
        if isinstance(answer, BaseException):
            raise answer
        return (name, [], list(answer))


class BlocklistTest(unittest.TestCase):
    QUERY = IP_QUERIES["zen.spamhaus.org"]

    def look_up(self, answer):
        return guard.dnsbl_lookup(self.QUERY, FakeDns({self.QUERY: answer}))

    def check(self, table=None, **changes):
        return guard.check_blocklists(make_config(**changes), resolve=FakeDns(table))

    def test_the_lists_checked(self):
        self.assertEqual(guard.IP_LISTS, tuple(IP_QUERIES))
        self.assertEqual(guard.DOMAIN_LISTS, ("dbl.spamhaus.org",))

    def test_reversed_ip_query(self):
        dns = FakeDns()
        guard.check_blocklists(make_config(), resolve=dns)
        self.assertIn("78.217.124.187.zen.spamhaus.org", dns.queries)
        self.assertCountEqual(dns.queries, ALL_QUERIES.values())

    def test_the_configured_ip_and_domain_are_checked(self):
        dns = FakeDns()
        guard.check_blocklists(
            make_config(ip="192.0.2.7", domain="platform.invalid"), resolve=dns)
        self.assertCountEqual(
            dns.queries,
            ["7.2.0.192.%s" % name for name in IP_QUERIES]
            + ["platform.invalid.dbl.spamhaus.org"])

    def test_nxdomain_is_clear(self):
        self.assertEqual(self.look_up(no_such_name()), "clear")
        self.assertEqual(self.check(), dict.fromkeys(ALL_QUERIES, "clear"))

    def test_refused_answer_is_unknown_not_listed(self):
        for address in ("127.255.255.254", "127.255.255.252", "127.255.255.255",
                        "127.255.255.0"):
            self.assertEqual(self.look_up([address]), "unknown", address)
        self.assertEqual(
            self.look_up(["127.255.255.254", "127.255.255.255"]), "unknown")

    def test_real_listing_is_listed(self):
        for address in ("127.0.0.2", "127.0.0.11", "127.0.1.2", "127.255.254.255"):
            self.assertEqual(self.look_up([address]), "listed", address)
        # One real code among refusals is still a listing.
        self.assertEqual(self.look_up(["127.255.255.254", "127.0.0.2"]), "listed")

    def test_an_answer_that_is_no_list_code_is_unknown(self):
        # For instance a resolver that sends missing names to a web page.
        for answer in (["192.0.2.1"], ["128.0.0.2"], ["126.255.255.255"], [],
                       ["not an address"]):
            self.assertEqual(self.look_up(answer), "unknown", answer)

    def test_timeout_is_unknown(self):
        for error in (socket.timeout("timed out"), TimeoutError(),
                      socket.gaierror(socket.EAI_AGAIN, "Temporary failure")):
            self.assertEqual(self.look_up(error), "unknown", repr(error))

    def test_other_resolver_errors_are_unknown(self):
        for error in (socket.gaierror(socket.EAI_FAIL, "failure"), socket.gaierror(),
                      socket.herror(1, "Unknown host"), OSError("unreachable"),
                      UnicodeError("label too long"), RuntimeError("broken")):
            self.assertEqual(self.look_up(error), "unknown", repr(error))
        self.assertEqual(
            guard.dnsbl_lookup(self.QUERY, lambda name: None), "unknown")

    def test_a_lookup_that_hangs_is_unknown(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hang(name):
            if name == self.QUERY:
                release.wait(30)
            raise no_such_name()

        with unittest.mock.patch.object(guard, "DNS_TIMEOUT", 0.2):
            found = guard.check_blocklists(make_config(), resolve=hang)
        self.assertFalse(release.is_set())
        self.assertEqual(found, dict(
            dict.fromkeys(ALL_QUERIES, "clear"), **{"zen.spamhaus.org": "unknown"}))

    def test_each_list_gets_its_own_answer(self):
        found = self.check({
            IP_QUERIES["zen.spamhaus.org"]: TimeoutError(),
            IP_QUERIES["bl.spamcop.net"]: ["127.0.0.2"],
            IP_QUERIES["dnsbl-1.uceprotect.net"]: ["127.255.255.254"],
            ALL_QUERIES["dbl.spamhaus.org"]: ["127.0.1.2"],
        })
        self.assertEqual(found, {
            "zen.spamhaus.org": "unknown",
            "b.barracudacentral.org": "clear",
            "bl.spamcop.net": "listed",
            "dnsbl-1.uceprotect.net": "unknown",
            "dbl.spamhaus.org": "listed",
        })

    def test_an_ip_that_is_not_ipv4_is_unknown_and_not_queried(self):
        # A made-up query would not exist, which would read as "clear".
        for ip in ("2001:db8::1", "mail.platform.invalid", "187.124.217",
                   "187.124.217.999"):
            dns = FakeDns()
            found = guard.check_blocklists(make_config(ip=ip), resolve=dns)
            self.assertEqual(found, dict(
                dict.fromkeys(IP_QUERIES, "unknown"), **{"dbl.spamhaus.org": "clear"}), ip)
            self.assertEqual(dns.queries, [ALL_QUERIES["dbl.spamhaus.org"]], ip)

    def test_the_system_resolver_is_the_default(self):
        for function in (guard.dnsbl_lookup, guard.check_blocklists):
            self.assertIs(inspect.signature(function).parameters["resolve"].default,
                          socket.gethostbyname_ex)


PAUSE_REASON = "250 external recipients in 60 min"
LISTS = ("zen.spamhaus.org", "b.barracudacentral.org", "bl.spamcop.net",
         "dnsbl-1.uceprotect.net", "dbl.spamhaus.org")


def lists(**changes):
    """All lists clear, except those named by their first label."""
    found = dict.fromkeys(LISTS, "clear")
    for label, verdict in changes.items():
        [name] = [n for n in LISTS if n.partition(".")[0] == label]
        found[name] = verdict
    return found


class StatusTest(PauseTestCase):
    def status(self, blocklists=None, error=None):
        return guard.build_status(
            self.state, lists() if blocklists is None else blocklists, error, NOW)

    def test_status_shape(self):
        self.assertEqual(self.status(), {
            "state": "ok", "checkedAt": NOW.isoformat(), "pausedCount": 0,
            "blocklists": lists(), "reason": None})
        self.assertEqual(self.status({})["state"], "ok")  # nothing checked yet

    def test_status_has_no_at_sign(self):
        self.pause()
        self.pause("other@client.invalid", reason="asked by owner@client.invalid")
        self.state["exempt_hits"] = {"admin@murzaktech.tech": "volume"}
        self.assertEqual(len(self.state["incidents"]), 2)
        status = self.status(
            dict(lists(zen="listed"), **{"x@client.invalid": "listed",
                                         "bl.spamcop.net": "y@client.invalid"}),
            error="GuardError: no mailbox found for shop@client.invalid")
        self.assertEqual(status["pausedCount"], 2)
        self.assertNotIn("@", json.dumps(status))

    def test_status_says_nothing_about_failed_pauses(self):
        error = "StalwartError: no pause for shop@client.invalid"
        without = self.status(error=error)
        self.state["failed_pauses"] = {self.ADDRESS: "volume"}
        self.assertEqual(self.status(error=error), without)
        self.assertNotIn("@", json.dumps(without))

    def test_status_keeps_only_known_lists_and_verdicts(self):
        status = self.status({"zen.spamhaus.org": "odd", "mail.internal.invalid": "listed"})
        self.assertEqual(status["blocklists"], {"zen.spamhaus.org": "unknown"})
        self.assertEqual(status["state"], "warn")

    def test_status_fail_on_listing_or_error_warn_on_unknown_or_paused(self):
        listed = self.status(lists(zen="listed", dbl="listed", bl="unknown"))
        self.assertEqual(listed["state"], "fail")
        self.assertEqual(listed["reason"], "listed on zen.spamhaus.org, dbl.spamhaus.org")
        failed = self.status(error="StalwartError: Stalwart API: HTTP 500")
        self.assertEqual(failed["state"], "fail")
        self.assertEqual(failed["reason"], "guard run failed: StalwartError")
        both = self.status(lists(zen="listed"), error="OSError: disk full")
        self.assertEqual(
            both["reason"], "guard run failed: OSError; listed on zen.spamhaus.org")
        unknown = self.status(lists(zen="unknown"))
        self.assertEqual((unknown["state"], unknown["reason"]), ("warn", None))
        self.assertEqual(self.status(error="")["state"], "fail")
        self.pause()
        paused = self.status()
        self.assertEqual(
            (paused["state"], paused["pausedCount"], paused["reason"]), ("warn", 1, None))
        self.assertEqual(self.status(error="OSError: x")["state"], "fail")

    def test_status_reason_holds_no_internal_detail(self):
        details = (
            "GuardError: cannot load /var/lib/murzak/mail-guard/state.json: not valid JSON",
            "StalwartError: Stalwart API: URLError: stalwart-x7f2:8080 refused",
            "CalledProcessError: Command '['docker', 'logs', 'stalwart-x7f2']' failed",
            "TimeoutExpired: docker timed out",
            "ValueError: Invalid header value b'Bearer %s'" % API_KEY,
        )
        for error in details:
            name = error.partition(":")[0]
            self.assertEqual(
                self.status(error=error)["reason"], "guard run failed: " + name)
        # Text that does not start with an error's name is left out altogether.
        for error in ("cannot read /etc/murzak/mail-guard.env", API_KEY,
                      API_KEY + ": refused", "stalwart-x7f2: refused",
                      "shop@client.invalid", "X" * 500 + "Error: y", ""):
            self.assertEqual(self.status(error=error)["reason"], "guard run failed", error)


class AlertTestCase(PauseTestCase):
    def setUp(self):
        super().setUp()
        self.admin = FakeSMTP()

    def run_alerts(self, after=timedelta(0), blocklists=None, error=None):
        """One run's alerting; the messages it sent."""
        now = NOW + after
        due = guard.alerts_due(
            self.state, lists() if blocklists is None else blocklists, error, now)
        before = len(self.admin.sent)
        guard.send_alerts(
            self.cfg, self.state, due, now,
            mailer=functools.partial(guard.send_mails, smtp_factory=self.admin))
        sent = self.admin.sent[before:]
        self.assertEqual(len(sent), len(due))
        return sent


class AlertsDueTest(AlertTestCase):
    def test_one_alert_per_incident_then_daily_reminder(self):
        self.pause()
        [incident] = self.state["incidents"]
        [first] = self.run_alerts()
        self.assertEqual(incident["alerted"], NOW.isoformat())
        self.assertEqual(
            self.state["alerts"], {"incident:" + incident["id"]: NOW.isoformat()})
        self.assertEqual(self.run_alerts(timedelta(minutes=5)), [])
        self.assertEqual(self.run_alerts(timedelta(hours=23, minutes=59)), [])
        [reminder] = self.run_alerts(timedelta(hours=24, minutes=1))
        self.assertEqual(self.run_alerts(timedelta(hours=24, minutes=6)), [])
        self.assertEqual(len(self.run_alerts(timedelta(hours=48, minutes=1))), 1)
        self.assertEqual(incident["alerted"], NOW.isoformat())  # when first told
        self.assertEqual(first["To"], "ops@platform.invalid")
        self.assertEqual(first["From"], "alerts@murzaktech.tech")
        for message in (first, reminder):
            self.assertIn(self.ADDRESS, message["Subject"])
            body = message.get_content()
            self.assertIn(PAUSE_REASON, body)
            self.assertIn("murzak-mail-guard unpause " + self.ADDRESS, body)
            # F7: what the pause does not stop, and what to do about it now.
            self.assertIn("already queued", body)
            self.assertIn("still being delivered", body)
            self.assertIn("delete it from the queue now", body)
            self.assertIn("Unpausing a mailbox", body)
        self.assertNotIn("reminder", first["Subject"])
        self.assertIn("reminder", reminder["Subject"])

    def test_each_incident_has_its_own_alert(self):
        self.pause()
        self.run_alerts()
        self.pause("other@client.invalid", now=LATER)
        [message] = self.run_alerts(timedelta(hours=2))
        self.assertIn("other@client.invalid", message["Subject"])

    def test_closed_incident_sends_nothing(self):
        self.pause()
        self.run_alerts()
        guard.unpause(self.api, self.state, self.ADDRESS, "joe", LATER)
        self.assertEqual(self.run_alerts(timedelta(hours=25)), [])
        self.pause(now=NOW + timedelta(hours=26))  # a new incident, told at once
        self.assertEqual(len(self.run_alerts(timedelta(hours=26))), 1)

    def test_unconfirmed_pause_alert_says_it_may_still_send(self):
        self.pause()
        self.state["paused"][self.ADDRESS]["confirmed"] = False
        [message] = self.run_alerts()
        self.assertIn("NOT confirmed", message["Subject"])
        self.assertIn("may still be able to send", message.get_content())

    def test_new_listing_alerts_then_daily_and_again_after_it_clears(self):
        listed = lists(zen="listed")
        [message] = self.run_alerts(blocklists=listed)
        self.assertIn("zen.spamhaus.org", message["Subject"])
        self.assertIn("zen.spamhaus.org", message.get_content())
        self.assertEqual(self.state["alerts"], {"bl:zen.spamhaus.org": NOW.isoformat()})
        self.assertEqual(self.run_alerts(timedelta(minutes=5), listed), [])
        # An unanswered check says nothing: the listing is not new when seen again.
        unknown = lists(zen="unknown")
        self.assertEqual(self.run_alerts(timedelta(minutes=30), unknown), [])
        self.assertEqual(self.run_alerts(timedelta(hours=1), listed), [])
        self.assertEqual(len(self.run_alerts(timedelta(hours=24), listed)), 1)
        self.assertEqual(self.run_alerts(timedelta(hours=25)), [])  # cleared
        self.assertEqual(self.state["alerts"], {})
        self.assertEqual(len(self.run_alerts(timedelta(hours=26), listed)), 1)

    def test_two_listings_are_two_alerts(self):
        self.assertEqual(
            len(self.run_alerts(blocklists=lists(zen="listed", dbl="listed"))), 2)

    def test_error_alerts_at_most_daily_even_when_it_comes_and_goes(self):
        error = "StalwartError: Stalwart API: HTTP 500"
        [message] = self.run_alerts(error=error)
        self.assertIn(error, message.get_content())  # admins get the detail
        self.assertEqual(list(self.state["alerts"]), ["error"])
        self.assertEqual(self.run_alerts(timedelta(minutes=5), error=error), [])
        self.assertEqual(self.run_alerts(timedelta(minutes=10)), [])
        self.assertEqual(self.run_alerts(timedelta(minutes=15), error=error), [])
        self.assertEqual(len(self.run_alerts(timedelta(hours=24), error=error)), 1)

    def test_exempt_trigger_alerts_but_records_no_pause(self):
        self.state["exempt_hits"] = {"admin@murzaktech.tech": "volume"}
        [message] = self.run_alerts()
        self.assertEqual(
            list(self.state["alerts"]), ["exempt:admin@murzaktech.tech:volume"])
        self.assertIn("admin@murzaktech.tech", message["Subject"])
        self.assertIn("volume", message.get_content())
        self.assertIn("NOT paused", message.get_content())
        self.assertEqual(self.state["paused"], {})
        self.assertEqual(self.state["incidents"], [])
        self.assertEqual(self.fake.requests, [])

    def test_exempt_hit_alerts_at_most_daily_per_sender_and_trigger(self):
        hits = {"admin@murzaktech.tech": "volume"}
        self.state["exempt_hits"] = hits
        self.run_alerts()
        self.assertEqual(self.run_alerts(timedelta(minutes=5)), [])
        self.state["exempt_hits"] = {}  # under the trigger for a while
        self.assertEqual(self.run_alerts(timedelta(hours=1)), [])
        self.state["exempt_hits"] = hits
        self.assertEqual(self.run_alerts(timedelta(hours=2)), [])
        self.state["exempt_hits"] = {"admin@murzaktech.tech": "bounce_surge"}
        self.assertEqual(len(self.run_alerts(timedelta(hours=3))), 1)
        self.state["exempt_hits"] = hits
        self.assertEqual(len(self.run_alerts(timedelta(hours=24))), 1)

    def test_failed_pause_alerts_despite_an_earlier_error_mail(self):
        self.assertEqual(len(self.run_alerts(error="OSError: unrelated")), 1)
        # A pause that is refused and rolled back leaves no record and no incident.
        self.fake.ignore_updates = True
        with self.assertRaises(guard.GuardError):
            self.pause()
        self.assertEqual((self.state["paused"], self.state["incidents"]), ({}, []))
        self.state["failed_pauses"] = {self.ADDRESS: "policy_blocks"}
        [message] = self.run_alerts(
            timedelta(minutes=5), error="StalwartError: kept other permissions")
        self.assertEqual(
            list(self.state["alerts"]),
            ["error", "failed:%s:policy_blocks" % self.ADDRESS])
        self.assertIn("could NOT pause " + self.ADDRESS, message["Subject"])
        body = message.get_content()
        self.assertIn("tried and could NOT pause " + self.ADDRESS, body)
        self.assertIn("may still be sending", body)
        self.assertIn("policy_blocks", body)
        self.assertIn("murzak-mail-guard pause %s --reason" % self.ADDRESS, body)

    def test_failed_pause_alerts_at_most_daily_per_sender_and_trigger(self):
        failed = {self.ADDRESS: "volume"}
        self.state["failed_pauses"] = failed
        self.assertEqual(len(self.run_alerts()), 1)
        self.assertEqual(self.run_alerts(timedelta(minutes=5)), [])
        self.state["failed_pauses"] = {}  # not tried in this run
        self.assertEqual(self.run_alerts(timedelta(hours=1)), [])
        self.state["failed_pauses"] = failed
        self.assertEqual(self.run_alerts(timedelta(hours=2)), [])
        self.state["failed_pauses"] = {self.ADDRESS: "bounce_surge"}
        self.assertEqual(len(self.run_alerts(timedelta(hours=3))), 1)
        self.state["failed_pauses"] = dict(failed, **{"other@client.invalid": "volume"})
        [message] = self.run_alerts(timedelta(hours=4))
        self.assertIn("other@client.invalid", message["Subject"])
        self.assertEqual(len(self.run_alerts(timedelta(hours=24))), 1)

    def test_failed_pause_and_exempt_hit_do_not_share_a_sent_time(self):
        self.state["exempt_hits"] = {self.ADDRESS: "volume"}
        self.run_alerts()
        self.state["failed_pauses"] = {self.ADDRESS: "volume"}
        [message] = self.run_alerts(timedelta(minutes=5))
        self.assertIn("could NOT pause", message["Subject"])

    def test_nothing_to_report_sends_nothing(self):
        self.assertEqual(self.run_alerts(blocklists=lists(zen="unknown")), [])
        self.assertEqual(self.state, empty_state())

    def test_an_alert_is_due_until_it_is_sent(self):
        self.pause()
        for _ in range(2):
            self.assertEqual(
                len(guard.alerts_due(self.state, lists(), None, NOW)), 1)
        self.assertEqual(self.state["alerts"], {})
        self.assertIsNone(self.state["incidents"][0]["alerted"])


class SendAlertsTest(AlertTestCase):
    def test_alert_body_contains_no_secrets(self):
        self.cfg = make_config(stalwart_auth="basic", stalwart_user="guard-api")
        blob = base64.b64encode(("guard-api:" + API_KEY).encode()).decode()
        secrets = (API_KEY, SMTP_PASSWORD, blob)
        self.api = guard.StalwartApi(self.cfg, opener=self.fake)
        self.pause(reason="key %s password %s" % (API_KEY, SMTP_PASSWORD))
        self.state["exempt_hits"] = {"admin@murzaktech.tech": "volume"}
        sent = self.run_alerts(
            blocklists=lists(zen="listed"),
            error="ValueError: %s then %s then Basic %s" % secrets)
        self.assertEqual(len(sent), 4)
        for message in sent:
            for secret in secrets:
                self.assertNotIn(secret, message["Subject"])
                self.assertNotIn(secret, message.get_content())
                self.assertNotIn(secret, message.as_string())
        self.assertIn("<redacted>", "".join(m.get_content() for m in sent))

    def alerts(self):
        self.pause()
        self.state["exempt_hits"] = {"admin@murzaktech.tech": "volume"}
        due = guard.alerts_due(self.state, lists(zen="listed"), None, NOW)
        self.assertEqual(len(due), 3)
        return due

    def test_only_sent_alerts_are_recorded_and_all_are_tried(self):
        due = self.alerts()
        self.assertTrue(due[0].key.startswith("incident:"))
        tried = []

        def mailer(cfg, mails):
            tried.extend((m.to, m.subject) for m in mails)
            return ["TimeoutError" if m.subject == due[0].subject else None  # the incident
                    for m in mails]

        with self.assertRaises(guard.GuardError) as caught:
            guard.send_alerts(self.cfg, self.state, due, NOW, mailer=mailer)
        self.assertEqual(tried, [(["ops@platform.invalid"], a.subject) for a in due])
        self.assertEqual(
            self.state["alerts"], {a.key: NOW.isoformat() for a in due[1:]})
        self.assertIsNone(self.state["incidents"][0]["alerted"])
        self.assertIn("1 of 3", str(caught.exception))
        self.assertIn("TimeoutError", str(caught.exception))
        again = guard.alerts_due(self.state, lists(zen="listed"), None, NOW)
        self.assertEqual([a.key for a in again], [due[0].key])

    def test_send_failure_message_holds_no_secret(self):
        due = self.alerts()

        def mailer(cfg, mails):
            raise RuntimeError("login %s %s" % (SMTP_PASSWORD, API_KEY))

        with self.assertRaises(guard.GuardError) as caught:
            guard.send_alerts(self.cfg, self.state, due, NOW, mailer=mailer)
        error = caught.exception
        self.assertIn("3 of 3", str(error))
        self.assertIn("RuntimeError", str(error))
        for secret in (SMTP_PASSWORD, API_KEY):
            self.assertNotIn(secret, shown(error))
        self.assertIsNone(error.__context__)
        self.assertEqual(self.state["alerts"], {})

    def test_a_subject_is_one_line(self):
        # A line break would make the mail unsendable, on every run.
        self.state["exempt_hits"] = {"odd name@client.invalid": "volume"}
        [message] = self.run_alerts()
        self.assertIn("odd name@client.invalid", message["Subject"])

    def test_send_mails_is_the_default_mailer(self):
        for function in (guard.send_alerts, guard.pause, guard.retry_pause, guard.run):
            default = inspect.signature(function).parameters["mailer"].default
            self.assertIs(default, guard.send_mails, function.__name__)

    def test_a_batch_uses_one_connection_and_one_sign_in(self):  # F3
        self.alerts()
        self.assertEqual(len(self.run_alerts(blocklists=lists(zen="listed"))), 3)
        self.assertEqual((len(self.admin.connections), len(self.admin.logins)), (1, 1))

    def test_refused_sign_in_holds_back_all_mail_for_an_hour(self):  # F3
        due = self.alerts()
        self.admin.login_error = smtplib.SMTPAuthenticationError(535, SMTP_PASSWORD.encode())
        mailer = functools.partial(guard.send_mails, smtp_factory=self.admin)
        with self.assertRaises(guard.GuardError) as caught:
            guard.send_alerts(self.cfg, self.state, due, NOW, mailer=mailer)
        self.assertIn("3 of 3", str(caught.exception))
        self.assertNotIn(SMTP_PASSWORD, shown(caught.exception))
        self.assertEqual(len(self.admin.logins), 1)  # the batch stopped at the sign-in
        self.assertEqual(self.state["alerts"], {})  # still due
        self.assertEqual(self.state["mail_held_until"], (NOW + timedelta(hours=1)).isoformat())
        self.admin.login_error = None
        for later in (timedelta(minutes=5), timedelta(minutes=59)):
            with self.assertRaises(guard.GuardError) as caught:
                guard.send_alerts(self.cfg, self.state, due, NOW + later, mailer=mailer)
            self.assertIn("held back", str(caught.exception))
        self.assertEqual(len(self.admin.connections), 1)  # no attempt while held back
        guard.send_alerts(self.cfg, self.state, due, NOW + timedelta(hours=1), mailer=mailer)
        self.assertEqual(len(self.admin.sent), 3)
        self.assertEqual(len(self.state["alerts"]), 3)


class MainTest(unittest.TestCase):
    def test_exits_2_with_usage(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(guard.main([]), 2)
        self.assertIn("usage: murzak-mail-guard", err.getvalue())


# ---- Run, docker log reader and CLI ----

RUN_NOW = datetime(2026, 11, 25, 16, 0, 0, tzinfo=timezone.utc)  # after every fixture line
BURST = "burst@client.invalid"
GMAIL_BLOCKED = ("Code: 550, Enhanced code: 5.7.26, Message: This mail has been blocked "
                 "because the sender is unauthenticated")
STALWART_PS = "coolify-stalwart-x9k2 stalwartlabs/stalwart:v0.16.27\n"
PAUSED_VALUE = {"@type": "Merge", "enabledPermissions": {},
                "disabledPermissions": {"emailSend": True}}


def burst_lines(sender=BURST, first_qid=7000, count=3, end=RUN_NOW - timedelta(minutes=5)):
    """count Gmail 5.7.26 rejections of authenticated mail, one message each."""
    lines = []
    for n in range(count):
        qid = str(first_qid + n)
        ts = end - timedelta(minutes=count - n)
        recipient = "user%d@freemail%d.invalid" % (n, n % 2)  # two recipient domains
        lines.append(queued(qid, sender, [recipient], ts))
        lines.append(outcome("delivery.message-rejected", qid, sender, recipient, ts,
                             code=550, details=GMAIL_BLOCKED))
    return lines


def blast_lines(sender, count, qid="8000", ts=RUN_NOW - timedelta(minutes=5)):
    """One message from sender to count external recipients."""
    return [queued(qid, sender, ["r%d@freemail.invalid" % n for n in range(count)], ts)]


def iso(ts):
    return ts.astimezone(timezone.utc).isoformat()


def ehlo_line(ts):
    return ('%s INFO SMTP EHLO command (smtp.ehlo) listenerId = "smtp", '
            'domain = "mx.example.invalid"' % stamp(ts))


class FakeDocker:
    """A subprocess.run for `docker ps` and `docker logs`."""

    def __init__(self, ps=STALWART_PS):
        self.ps = ps
        self.stdout = ""
        self.stderr = ""
        self.returncode = 0
        self.error = None
        self.calls = []
        self.on_call = None

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        if self.on_call:
            self.on_call(args)
        if self.error:
            raise self.error
        if args[1] == "ps":
            out, err = self.ps, ""
        else:
            out, err = self.stdout, self.stderr
        return subprocess.CompletedProcess(
            args, self.returncode, out.encode("utf-8"), err.encode("utf-8"))

    def logs_calls(self):
        return [args for args, _ in self.calls if args[1] == "logs"]

    def since(self):
        args = self.logs_calls()[-1]
        return datetime.fromisoformat(args[args.index("--since") + 1])


class RunTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = pathlib.Path(directory.name)
        self.state_path = self.directory / "state.json"
        self.status_path = self.directory / "status.json"
        self.fake = FakeStalwart([
            account("b1", BURST),
            account("adm", "admin@murzaktech.tech"),
            account("o1", "other@client.invalid"),
        ])
        self.cfg = make_config(state_dir=self.directory)
        self.api = guard.StalwartApi(self.cfg, opener=self.fake)
        self.docker = FakeDocker()
        self.dns = FakeDns()
        self.mail = []
        self.mail_error = None
        self.mailer_calls = 0
        self.stderr = io.StringIO()

    def mailer(self, cfg, mails):
        self.mailer_calls += 1
        if self.mail_error:
            raise self.mail_error
        self.mail.extend((list(m.to), m.subject, m.body) for m in mails)
        return [None] * len(mails)

    def run_guard(self, lines=(), now=RUN_NOW, stderr_lines=()):
        self.docker.stdout = "".join(line + "\n" for line in lines)
        self.docker.stderr = "".join(line + "\n" for line in stderr_lines)
        with contextlib.redirect_stderr(self.stderr):
            return guard.run(self.cfg, self.state_path, self.status_path, now,
                             self.api, self.docker, self.dns, self.mailer)

    def saved(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def save(self, state):
        guard.save_atomic(self.state_path, state)

    def status(self):
        text = self.status_path.read_text(encoding="utf-8")
        self.assertNotIn("@", text)
        return json.loads(text)

    def notices(self):
        return [m for m in self.mail if m[1] == guard.PAUSE_NOTICE_SUBJECT]

    def admin_mail(self):
        return [m for m in self.mail if m[0] == self.cfg.admin_emails]


class RunTest(RunTestCase):
    def test_run_pauses_sender_from_fixture_burst(self):
        self.assertEqual(self.run_guard(LINES + burst_lines()), 0)
        self.assertEqual(self.fake.accounts["b1"]["permissions"], PAUSED_VALUE)
        record = self.saved()["paused"][BURST]
        self.assertTrue(record["confirmed"])
        self.assertIn("blocked by policy", record["reason"])
        self.assertEqual(self.notices(), [([BURST], guard.PAUSE_NOTICE_SUBJECT,
                                           guard.PAUSE_NOTICE_BODY)])
        [alert] = self.admin_mail()
        self.assertIn("sending paused for %s" % BURST, alert[1])
        self.assertEqual(len(self.mail), 2)
        status = self.status()
        self.assertEqual((status["state"], status["pausedCount"]), ("warn", 1))

    def test_burst_on_stderr_is_read(self):  # R36
        self.assertEqual(self.run_guard([], stderr_lines=burst_lines()), 0)
        self.assertIn(BURST, self.saved()["paused"])

    def test_second_run_does_not_pause_or_alert_again(self):
        self.run_guard(burst_lines())
        sent = len(self.mail)
        self.assertEqual(self.run_guard(burst_lines()), 0)
        self.assertEqual(len(self.mail), sent)
        self.assertEqual(len(self.fake.calls("x:Account/set")), 1)

    def test_exempt_admin_burst_alerts_without_pause(self):
        self.assertEqual(self.run_guard(burst_lines("admin@murzaktech.tech")), 0)
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(self.saved()["paused"], {})
        self.assertEqual(self.saved()["exempt_hits"],
                         {"admin@murzaktech.tech": "policy_blocks"})
        [alert] = self.mail
        self.assertEqual(alert[0], self.cfg.admin_emails)
        self.assertIn("was not paused", alert[1])

    def test_exempt_hits_are_replaced_each_run(self):
        self.run_guard(burst_lines("admin@murzaktech.tech"))
        self.run_guard([], now=RUN_NOW + timedelta(hours=2))
        self.assertEqual(self.saved()["exempt_hits"], {})

    def test_alerts_from_is_never_paused(self):  # R56
        self.cfg = make_config(state_dir=self.directory, alerts_from="Guard@Platform.invalid")
        self.fake.accounts["g1"] = account("g1", "guard@platform.invalid")
        self.assertTrue(guard.is_exempt("guard@platform.invalid", self.cfg))
        self.assertEqual(self.run_guard(burst_lines("guard@platform.invalid")), 0)
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(self.saved()["exempt_hits"],
                         {"guard@platform.invalid": "policy_blocks"})

    def test_sender_with_no_mailbox_is_alerted_not_failed(self):  # R25
        self.assertEqual(self.run_guard(burst_lines("ghost@client.invalid")), 0)
        state = self.saved()
        self.assertEqual(state["exempt_hits"], {"ghost@client.invalid": "policy_blocks"})
        self.assertEqual(state["failed_pauses"], {})
        self.assertEqual(self.status()["state"], "ok")

    def test_admin_role_account_is_alerted_not_paused(self):  # R25, R19
        self.fake.accounts["b1"]["roles"] = {"@type": "Admin"}
        self.assertEqual(self.run_guard(burst_lines()), 0)
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(self.saved()["exempt_hits"], {BURST: "policy_blocks"})

    def test_find_account_only_for_senders_that_could_cross_a_trigger(self):  # R29
        lines = blast_lines(BURST, 5) + blast_lines("other@client.invalid", 59, qid="8001")
        self.assertEqual(self.run_guard(lines), 0)
        self.assertEqual(self.fake.calls("x:Account/get"), [])

    def test_young_mailbox_volume_pauses_using_created_at(self):  # R40
        self.fake.accounts["b1"]["createdAt"] = (
            (RUN_NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(self.run_guard(blast_lines(BURST, 60)), 0)
        self.assertIn("new mailbox", self.saved()["paused"][BURST]["reason"])

    def test_old_mailbox_under_volume_is_not_paused(self):
        self.assertEqual(self.run_guard(blast_lines(BURST, 60)), 0)
        self.assertEqual(self.saved()["paused"], {})
        self.assertEqual(self.fake.calls("x:Account/set"), [])

    def test_volume_trigger_pauses(self):
        self.assertEqual(self.run_guard(blast_lines(BURST, 200)), 0)
        self.assertIn(BURST, self.saved()["paused"])


class UnpauseMarkerTest(RunTestCase):  # F1
    UNPAUSED = RUN_NOW + timedelta(minutes=1)

    def pause_then_unpause(self, aliases=None):
        if aliases:
            self.fake.accounts["b1"]["aliases"] = aliases
        self.assertEqual(self.run_guard(burst_lines()), 0)
        self.assertIn(BURST, self.saved()["paused"])
        state = guard.load_state(self.state_path)
        self.assertIs(guard.unpause(self.api, state, BURST, "owner", self.UNPAUSED), True)
        self.save(state)
        self.mail.clear()
        return state

    def late_outcomes(self, ts):
        """Newer outcomes of the burst's queued messages (the queue retries them)."""
        lines = []
        for n in range(3):
            qid = str(7000 + n)
            for recipient in ("user%d@freemail%d.invalid" % (n, n % 2), "late%d@other.invalid" % n):
                lines.append(outcome("delivery.dsn-perm-fail", qid, BURST, recipient, ts,
                                     code=550, details=GMAIL_BLOCKED))
        return lines

    def test_unpause_marks_every_address_of_the_account(self):
        state = self.pause_then_unpause({"0": {"name": "sales", "domainId": "c"}})
        self.assertEqual(state["unpaused"], {BURST: iso(self.UNPAUSED),
                                             "sales@client.invalid": iso(self.UNPAUSED)})

    def test_old_lines_and_late_outcomes_do_not_pause_again(self):
        self.pause_then_unpause()
        sets = len(self.fake.calls("x:Account/set"))
        for minutes in (5, 10, 30):
            now = RUN_NOW + timedelta(minutes=minutes)
            # A held cursor re-reads the old lines; the queue logs new outcomes.
            lines = burst_lines() + self.late_outcomes(now - timedelta(minutes=1))
            self.assertEqual(self.run_guard(lines, now=now), 0)
            self.assertEqual(self.saved()["paused"], {}, minutes)
        self.assertEqual(len(self.fake.calls("x:Account/set")), sets)
        self.assertEqual(self.mail, [])

    def test_fresh_abuse_after_an_unpause_pauses_again(self):
        self.pause_then_unpause()
        now = RUN_NOW + timedelta(minutes=10)
        fresh = burst_lines(first_qid=9000, end=now - timedelta(minutes=1))
        self.assertEqual(self.run_guard(burst_lines() + fresh, now=now), 0)
        self.assertTrue(self.saved()["paused"][BURST]["confirmed"])
        self.assertEqual([m[0] for m in self.notices()], [[BURST]])

    def test_marker_is_pruned_once_it_can_no_longer_matter(self):
        self.pause_then_unpause()
        self.run_guard([], now=self.UNPAUSED + timedelta(days=3, hours=23))
        self.assertIn(BURST, self.saved()["unpaused"])
        self.run_guard([], now=self.UNPAUSED + timedelta(days=4, minutes=1))
        self.assertEqual(self.saved()["unpaused"], {})


class PolicyTriggerScopeTest(RunTestCase):  # F6
    SENDERS = ("s1@client.invalid", "s2@client.invalid", "s3@client.invalid")

    def setUp(self):
        super().setUp()
        for n, sender in enumerate(self.SENDERS):
            self.fake.accounts["s%d" % n] = account("s%d" % n, sender)

    def bursts(self, senders, end=RUN_NOW - timedelta(minutes=5)):
        lines = []
        for n, sender in enumerate(senders):
            lines += burst_lines(sender, first_qid=7000 + 10 * n, end=end)
        return lines

    def ip_alerts(self):
        return [m for m in self.admin_mail() if "IP appears to be blocked" in m[1]]

    def test_one_recipient_domain_does_not_pause(self):
        lines = []
        for n in range(5):
            qid, recipient = str(7000 + n), "user%d@onlyone.invalid" % n
            lines += [queued(qid, BURST, [recipient], RUN_NOW - timedelta(minutes=9 - n)),
                      outcome("delivery.message-rejected", qid, BURST, recipient,
                              RUN_NOW - timedelta(minutes=9 - n), code=550,
                              details=GMAIL_BLOCKED)]
        self.assertEqual(self.run_guard(lines), 0)
        self.assertEqual(self.saved()["paused"], {})
        self.assertEqual(self.fake.calls("x:Account/set"), [])

    def test_two_senders_over_the_policy_trigger_are_both_paused(self):
        self.assertEqual(self.run_guard(self.bursts(self.SENDERS[:2])), 0)
        self.assertEqual(sorted(self.saved()["paused"]), list(self.SENDERS[:2]))
        self.assertEqual(self.ip_alerts(), [])

    def test_three_senders_mean_the_ip_is_blocked_and_nobody_is_paused(self):
        lines = self.bursts(self.SENDERS) + burst_lines("admin@murzaktech.tech", 7100)
        self.assertEqual(self.run_guard(lines), 0)
        state = self.saved()
        self.assertEqual(state["paused"], {})
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertEqual(state["ip_blocked"], list(self.SENDERS))
        self.assertEqual(state["exempt_hits"], {})
        [alert] = self.ip_alerts()
        for sender in self.SENDERS:
            self.assertIn(sender, alert[2])
        self.assertIn("paused nobody", alert[2])
        self.assertEqual(len(self.mail), 1)
        self.assertNotIn("@", self.status_path.read_text(encoding="utf-8"))
        # One alert, then a daily reminder.
        self.run_guard(lines, now=RUN_NOW + timedelta(minutes=5))
        self.assertEqual(len(self.ip_alerts()), 1)
        later = RUN_NOW + timedelta(hours=24)
        self.run_guard(self.bursts(self.SENDERS, end=later - timedelta(minutes=5)), now=later)
        self.assertEqual(len(self.ip_alerts()), 2)
        self.assertIn("reminder", self.ip_alerts()[1][1])

    def test_a_listed_ip_means_nobody_is_paused_for_policy_blocks(self):
        state = guard.load_state(self.state_path)
        state["runs"] = 1  # no blocklist check this run: the last results stand
        state["blocklists"] = lists(zen="listed")
        self.save(state)
        self.assertEqual(self.run_guard(burst_lines()), 0)
        self.assertEqual(self.status()["state"], "fail")  # listed
        self.assertEqual(self.saved()["paused"], {})
        [alert] = self.ip_alerts()
        self.assertIn(BURST, alert[2])
        self.assertIn("zen.spamhaus.org", alert[2])

    def test_a_listed_domain_alone_changes_nothing(self):
        state = guard.load_state(self.state_path)
        state["runs"] = 1
        state["blocklists"] = lists(dbl="listed")
        self.save(state)
        self.run_guard(burst_lines())
        self.assertIn(BURST, self.saved()["paused"])
        self.assertEqual(self.ip_alerts(), [])

    def test_other_triggers_still_pause_while_the_ip_is_blocked(self):
        lines = self.bursts(self.SENDERS) + blast_lines(self.SENDERS[0], 200, qid="8000")
        self.assertEqual(self.run_guard(lines), 0)
        self.assertEqual(list(self.saved()["paused"]), [self.SENDERS[0]])
        self.assertIn("external recipients", self.saved()["paused"][self.SENDERS[0]]["reason"])
        [alert] = self.ip_alerts()
        self.assertIn(self.SENDERS[0], alert[2])


class CursorTest(RunTestCase):
    def test_cursor_advances_to_newest_line(self):  # R27: any line, not only events
        newest = RUN_NOW - timedelta(seconds=30)
        self.assertEqual(self.run_guard(burst_lines() + [ehlo_line(newest)]), 0)
        self.assertEqual(self.saved()["cursor"], iso(newest))
        self.run_guard([])
        self.assertEqual(self.docker.since(), newest)
        self.assertEqual(self.saved()["cursor"], iso(newest))  # unchanged without lines

    def test_first_run_reads_last_60_minutes(self):
        self.run_guard([])
        self.assertEqual(self.docker.since(), RUN_NOW - timedelta(minutes=60))
        self.assertIsNone(self.saved()["cursor"])

    def test_cursor_older_than_log_reads_all_available(self):
        state = guard.load_state(self.state_path)
        state["cursor"] = iso(datetime(2026, 10, 1, tzinfo=timezone.utc))
        state["runs"] = 1
        self.save(state)
        lines = LINES + burst_lines()
        self.assertEqual(self.run_guard(lines), 0)
        self.assertEqual(self.docker.since(), datetime(2026, 10, 1, tzinfo=timezone.utc))
        self.assertIn(BURST, self.saved()["paused"])
        newest = max(datetime.fromisoformat(line[:20]) for line in lines)
        self.assertEqual(self.saved()["cursor"], iso(newest))

    def test_cursor_in_the_future_is_not_trusted(self):
        state = guard.load_state(self.state_path)
        state["cursor"] = iso(RUN_NOW + timedelta(days=1))
        self.save(state)
        self.run_guard([])
        self.assertEqual(self.docker.since(), RUN_NOW - timedelta(minutes=60))

    def test_cursor_never_passes_now(self):
        self.run_guard([ehlo_line(RUN_NOW + timedelta(hours=1))])
        self.assertEqual(self.saved()["cursor"], iso(RUN_NOW))


class LogReaderTest(unittest.TestCase):
    def test_container_found_by_image_not_name(self):  # R28
        docker = FakeDocker(
            "stalwart-mail someone/stalwart:1\n"
            "coolify-x9k2 stalwartlabs/stalwart:v0.16.27\n"
            "lookalike stalwartlabs/stalwart-fake:1\n")
        self.assertEqual(guard.find_stalwart_container(docker), "coolify-x9k2")
        [(args, kwargs)] = docker.calls
        self.assertEqual(args, ["docker", "ps", "--format", "{{.Names}} {{.Image}}"])
        self.assertNotIn("--filter", args)
        self.assertTrue(kwargs.get("timeout"))
        for image in ("stalwartlabs/stalwart", "stalwartlabs/stalwart@sha256:" + "a" * 64,
                      "docker.io/stalwartlabs/stalwart:latest",
                      "stalwartlabs/stalwart:v0.16@sha256:" + "b" * 64):
            self.assertEqual(guard.find_stalwart_container(FakeDocker("c1 %s\n" % image)),
                             "c1", image)

    def test_no_or_two_stalwart_containers_raise(self):
        for ps in ("", "web nginx:1\n",
                   "a stalwartlabs/stalwart:1\nb stalwartlabs/stalwart:2\n"):
            with self.assertRaises(guard.GuardError, msg=ps):
                guard.find_stalwart_container(FakeDocker(ps))

    def test_read_log_merges_stderr(self):  # R36: Stalwart logs to stderr
        docker = FakeDocker()
        docker.stdout = "out line"
        docker.stderr = "err one\nerr two\n"
        since = datetime(2026, 11, 25, 11, 0, 5, 123456, tzinfo=timezone.utc)
        self.assertEqual(guard.read_log("c1", since, docker),
                         ["out line", "err one", "err two"])
        [(args, kwargs)] = docker.calls
        self.assertEqual(args[:2], ["docker", "logs"])
        self.assertEqual(args[-1], "c1")
        self.assertEqual(datetime.fromisoformat(args[args.index("--since") + 1]),
                         since.replace(microsecond=0))
        self.assertTrue(kwargs.get("timeout"))
        self.assertEqual(kwargs.get("stderr"), subprocess.PIPE)

    def test_read_log_splits_on_newline_only(self):  # R38
        docker = FakeDocker()
        docker.stderr = "one two\x0cthree\x1c\x85four\r\nfive\n\n"
        self.assertEqual(guard.read_log("c1", NOW, docker),
                         ["one two\x0cthree\x1c\x85four", "five"])

    def test_docker_failures_raise_guard_error(self):
        for error in (subprocess.TimeoutExpired(["docker"], 5), FileNotFoundError(2, "nope")):
            docker = FakeDocker()
            docker.error = error
            with self.assertRaises(guard.GuardError):
                guard.read_log("c1", NOW, docker)
        docker = FakeDocker()
        docker.returncode = 1
        with self.assertRaises(guard.GuardError):
            guard.find_stalwart_container(docker)


class RunFailureTest(RunTestCase):
    def old_cursor(self, runs=1):
        state = guard.load_state(self.state_path)
        state["cursor"] = iso(RUN_NOW - timedelta(minutes=20))
        state["runs"] = runs
        self.save(state)
        return state["cursor"]

    def test_api_failure_keeps_cursor_and_fails_status(self):
        cursor = self.old_cursor()
        self.fake.fail_with = (500, "boom")
        self.assertEqual(self.run_guard(burst_lines()), 1)
        state = self.saved()
        self.assertEqual(state["cursor"], cursor)
        self.assertIn(BURST, state["counters"])  # counted, so a re-read changes nothing
        self.assertEqual(state["failed_pauses"], {BURST: "policy_blocks"})  # R57
        status = self.status()
        self.assertEqual(status["state"], "fail")
        self.assertEqual(status["reason"], "guard run failed: StalwartError")  # R53
        subjects = [m[1] for m in self.admin_mail()]
        self.assertIn("Mail guard: a run failed", subjects)
        self.assertIn("Mail guard: could NOT pause %s" % BURST, subjects)
        [error_mail] = [m for m in self.admin_mail() if m[1] == "Mail guard: a run failed"]
        self.assertIn("StalwartError: Stalwart API: HTTP 500", error_mail[2])
        self.assertIn("StalwartError", self.stderr.getvalue())

    def test_one_failed_sender_does_not_stop_the_others(self):  # R24, R50
        self.fake.accounts["bad"] = account("bad", "aaa@client.invalid", permissions={})
        lines = burst_lines("aaa@client.invalid", first_qid=6000) + burst_lines()
        cursor = self.old_cursor()
        self.assertEqual(self.run_guard(lines), 1)
        state = self.saved()
        self.assertTrue(state["paused"][BURST]["confirmed"])
        self.assertEqual(state["failed_pauses"], {"aaa@client.invalid": "policy_blocks"})
        self.assertEqual(state["cursor"], cursor)
        self.assertEqual(self.status()["state"], "fail")

    def test_state_is_saved_when_pause_raised_after_changing_the_account(self):  # R50
        real = self.fake.answer
        updated = []

        def answer(name, args):
            result = real(name, args)
            if name == "x:Account/set":
                updated.append(name)
            return {} if updated else result

        self.fake.answer = answer
        self.assertEqual(self.run_guard(burst_lines()), 1)
        state = self.saved()
        self.assertFalse(state["paused"][BURST]["confirmed"])
        self.assertTrue([i for i in state["incidents"] if i["closed"] is None])

    def test_alert_failure_still_saves_cursor_and_fails(self):  # R26
        self.old_cursor()
        self.mail_error = guard.GuardError("could not send mail: ConnectionRefusedError")
        newest = burst_lines()[-1][:20]
        self.assertEqual(self.run_guard(burst_lines()), 1)
        state = self.saved()
        self.assertEqual(state["cursor"], iso(datetime.fromisoformat(newest)))
        self.assertIn(BURST, state["paused"])
        self.assertEqual(self.status()["reason"], "guard run failed: GuardError")

    def test_refused_sign_in_fails_runs_and_sends_nothing_for_an_hour(self):  # F3
        self.mail_error = guard.MailAuthError(
            "could not send mail: SMTPAuthenticationError (SMTP 535)")
        self.assertEqual(self.run_guard(burst_lines()), 1)
        self.assertEqual(self.mailer_calls, 1)  # the pause notice; then nothing more
        self.assertIn(BURST, self.saved()["paused"])
        self.assertEqual(self.saved()["mail_held_until"],
                         (RUN_NOW + timedelta(hours=1)).isoformat())
        self.assertEqual(self.status()["state"], "fail")
        self.mail_error = None
        for minutes in (5, 55):
            self.assertEqual(self.run_guard([], now=RUN_NOW + timedelta(minutes=minutes)), 1)
            self.assertEqual(self.status()["state"], "fail")
        self.assertEqual(self.mailer_calls, 1)
        self.assertEqual(self.run_guard([], now=RUN_NOW + timedelta(minutes=61)), 0)
        self.assertEqual(self.mailer_calls, 2)  # one batch: the alert still due
        self.assertEqual([m[1] for m in self.admin_mail()],
                         ["Mail guard: sending paused for %s" % BURST])

    def test_log_failure_keeps_cursor_and_still_alerts(self):
        cursor = self.old_cursor()
        self.docker.error = subprocess.TimeoutExpired(["docker"], 120)
        self.assertEqual(self.run_guard(burst_lines()), 1)
        self.assertEqual(self.saved()["cursor"], cursor)
        self.assertEqual(self.saved()["runs"], 2)
        self.assertEqual(self.status()["reason"], "guard run failed: GuardError")
        self.assertIn("Mail guard: a run failed", [m[1] for m in self.admin_mail()])

    def test_failed_run_keeps_last_blocklist_results(self):  # R54
        state = guard.load_state(self.state_path)
        state["runs"] = 1
        state["blocklists"] = lists(zen="listed")
        self.save(state)
        self.docker.error = FileNotFoundError(2, "no docker")
        self.assertEqual(self.run_guard([]), 1)
        status = self.status()
        self.assertEqual(status["blocklists"]["zen.spamhaus.org"], "listed")
        self.assertIn("listed on zen.spamhaus.org", status["reason"])
        self.assertEqual(self.dns.queries, [])

    def test_unexpected_error_fails_without_leaking_secrets(self):
        self.docker.error = ValueError("odd %s %s" % (API_KEY, SMTP_PASSWORD))
        self.assertEqual(self.run_guard([]), 1)
        self.assertEqual(self.status()["reason"], "guard run failed: ValueError")
        for secret in (API_KEY, SMTP_PASSWORD):
            self.assertNotIn(secret, self.stderr.getvalue())
            self.assertNotIn(secret, json.dumps(self.mail))
            self.assertNotIn(secret, self.state_path.read_text(encoding="utf-8"))
        self.assertIn("ValueError", self.stderr.getvalue())

    def test_unreadable_state_fails_without_overwriting_it(self):
        self.state_path.write_text("not json", encoding="utf-8")
        self.assertEqual(self.run_guard(burst_lines()), 1)
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "not json")
        self.assertEqual(self.status()["reason"], "guard run failed: GuardError")
        self.assertEqual(self.fake.calls("x:Account/set"), [])

    def test_file_modes(self):
        if os.name != "posix":
            self.skipTest("POSIX modes")
        self.run_guard([])
        self.assertEqual(stat.S_IMODE(os.stat(self.state_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.status_path).st_mode), 0o644)


class RunBlocklistTest(RunTestCase):
    def test_blocklists_only_every_sixth_run(self):
        self.dns.table = {IP_QUERIES["zen.spamhaus.org"]: ["127.0.0.2"]}
        counts = []
        for n in range(7):
            self.assertEqual(self.run_guard([], now=RUN_NOW + timedelta(minutes=5 * n)), 0)
            counts.append(len(self.dns.queries))
            self.assertEqual(self.status()["blocklists"]["zen.spamhaus.org"], "listed")
        self.assertEqual(counts, [5, 5, 5, 5, 5, 5, 10])
        self.assertEqual(self.saved()["runs"], 7)
        listed = [m for m in self.admin_mail() if "listed on zen" in m[1]]
        self.assertEqual(len(listed), 1)


class RetryTest(RunTestCase):
    def unconfirmed(self, address, ident="b1"):
        state = guard.load_state(self.state_path)
        state["paused"][address] = {"previous": dict(INHERIT), "reason": "first reason",
                                    "at": iso(RUN_NOW - timedelta(hours=1)),
                                    "account_id": ident, "confirmed": False}
        self.save(state)

    def test_unconfirmed_record_is_retried_by_account_id(self):  # R46, R48
        self.unconfirmed("sales@client.invalid")  # an alias no longer on b1
        self.assertEqual(self.run_guard([]), 0)
        self.assertEqual(self.fake.accounts["b1"]["permissions"], PAUSED_VALUE)
        record = self.saved()["paused"]["sales@client.invalid"]
        self.assertTrue(record["confirmed"])
        self.assertEqual(record["previous"], INHERIT)
        self.assertEqual([m[0] for m in self.notices()], [[BURST]])  # the account's own address

    def test_unconfirmed_record_of_a_deleted_account_is_closed(self):
        self.unconfirmed("gone@client.invalid", ident="zz")
        self.assertEqual(self.run_guard([]), 0)
        state = self.saved()
        self.assertEqual(state["paused"], {})
        self.assertFalse([i for i in state["incidents"] if i["closed"] is None])

    def test_record_left_unconfirmed_has_an_open_incident(self):  # R46
        self.unconfirmed(BURST)
        self.fake.fail_with = (503, "down")
        self.assertEqual(self.run_guard([]), 1)
        state = self.saved()
        self.assertFalse(state["paused"][BURST]["confirmed"])
        [incident] = [i for i in state["incidents"] if i["closed"] is None]
        self.assertEqual(incident["address"], BURST)
        self.assertIn("Mail guard: pause NOT confirmed for %s" % BURST,
                      [m[1] for m in self.admin_mail()])

    def test_unconfirmed_record_of_an_admin_account_is_not_retried(self):  # R19
        self.fake.accounts["b1"]["roles"] = {"@type": "Admin"}
        self.unconfirmed("sales@client.invalid")
        self.assertEqual(self.run_guard([]), 0)
        self.assertEqual(self.fake.calls("x:Account/set"), [])
        self.assertFalse(self.saved()["paused"]["sales@client.invalid"]["confirmed"])

    def test_one_attempt_per_account_per_run(self):
        self.unconfirmed(BURST)
        real = self.fake.answer
        updated = []

        def answer(name, args):  # every answer after the first update is lost
            result = real(name, args)
            if name == "x:Account/set":
                updated.append(name)
            return {} if updated else result

        self.fake.answer = answer
        self.assertEqual(self.run_guard(burst_lines()), 1)
        [error_mail] = [m for m in self.admin_mail() if m[1] == "Mail guard: a run failed"]
        self.assertNotIn("more)", error_mail[2])  # the retry pass did not try it again

    def test_record_for_another_account_is_alerted(self):  # R47
        self.fake.accounts["old1"] = account("old1", "renamed@client.invalid")
        state = guard.load_state(self.state_path)
        state["paused"][BURST] = {"previous": dict(INHERIT), "reason": "r",
                                  "at": iso(RUN_NOW), "account_id": "old1",
                                  "confirmed": True}
        self.save(state)
        self.assertEqual(self.run_guard(burst_lines()), 0)
        self.assertEqual(self.saved()["exempt_hits"], {BURST: "policy_blocks"})
        self.assertEqual(self.fake.calls("x:Account/set"), [])


class FakeFcntl:
    LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

    def __init__(self, busy=False):
        self.busy = busy
        self.calls = []

    def flock(self, descriptor, operation):
        self.calls.append(operation)
        if self.busy:
            raise BlockingIOError(11, "busy")


class LockTest(RunTestCase):
    def test_run_holds_the_state_lock(self):  # R23
        fake = FakeFcntl()
        seen = []
        self.docker.on_call = lambda args: seen.append(list(fake.calls))
        with unittest.mock.patch.object(guard, "fcntl", fake):
            self.assertEqual(self.run_guard([]), 0)
        self.assertTrue(seen)
        self.assertTrue(all(calls == [6] for calls in seen))
        self.assertTrue((self.directory / ".lock").exists())

    def test_busy_lock_fails_the_run(self):
        state = guard.load_state(self.state_path)
        state["cursor"] = "kept"
        self.save(state)
        with unittest.mock.patch.object(guard, "fcntl", FakeFcntl(busy=True)), \
                unittest.mock.patch.object(guard, "LOCK_TIMEOUT", 0):
            self.assertEqual(self.run_guard(burst_lines()), 1)
        self.assertEqual(self.saved()["cursor"], "kept")
        self.assertEqual(self.docker.calls, [])
        self.assertEqual(self.status()["reason"], "guard run failed: GuardError")


class CliTestCase(RunTestCase):
    def setUp(self):
        super().setUp()
        self.env_path = self.directory / "mail-guard.env"
        self.env_path.write_text(env_text(STATE_DIR=str(self.directory)), encoding="utf-8")
        self.out = io.StringIO()
        self.err = io.StringIO()
        for patch in (
            unittest.mock.patch.object(
                guard, "StalwartApi", functools.partial(guard.StalwartApi, opener=self.fake)),
            unittest.mock.patch.object(guard, "send_mails", self.mailer),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def main(self, *argv, env=None):
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err), \
                unittest.mock.patch.dict(os.environ, env or {}):
            return guard.main(list(argv) + ["--config", str(self.env_path)])

    def paused_record(self):
        state = guard.load_state(self.state_path)
        self.assertTrue(guard.pause(self.api, self.cfg, state, BURST, "a reason", NOW,
                                    mailer=self.mailer))
        self.save(state)
        self.mail.clear()


class CliTest(CliTestCase):
    def test_cli_unpause_records_actor(self):
        self.paused_record()
        self.assertEqual(self.main("unpause", BURST,
                                   env={"SUDO_USER": "alice", "USER": "root"}), 0)
        state = self.saved()
        self.assertEqual(state["paused"], {})
        self.assertEqual(state["incidents"][0]["closed_by"], "alice")
        self.assertEqual(self.fake.accounts["b1"]["permissions"], INHERIT)

    def test_cli_unpause_falls_back_to_user(self):
        self.paused_record()
        with unittest.mock.patch.dict(os.environ, {"USER": "bob"}):
            os.environ.pop("SUDO_USER", None)
            self.assertEqual(self.main("unpause", BURST), 0)
        self.assertEqual(self.saved()["incidents"][0]["closed_by"], "bob")

    def test_cli_unpause_that_restores_nothing_says_so_and_exits_1(self):  # F2
        for change in ("delete", "reuse"):
            self.paused_record()
            if change == "delete":
                del self.fake.accounts["b1"]
            else:
                self.fake.accounts["b1"]["createdAt"] = "2026-11-20T09:00:00Z"
            self.out, self.err = io.StringIO(), io.StringIO()
            self.assertEqual(self.main("unpause", BURST), 1, change)
            self.assertNotIn("unpaused", self.out.getvalue() + self.err.getvalue())
            self.assertIn("NOT restored", self.err.getvalue())
            self.assertEqual(self.saved()["paused"], {})
            self.fake.accounts["b1"] = account("b1", BURST)

    def test_cli_unpause_of_unpaused_address_exits_1(self):
        self.assertEqual(self.main("unpause", BURST), 1)
        self.assertIn("is not paused", self.err.getvalue())

    def test_cli_usage_error_exits_2(self):
        for argv in ([], ["bogus"], ["pause", BURST], ["unpause"], ["run", "extra"],
                     ["pause", "--reason", "x"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(guard.main(argv), 2, argv)
            self.assertIn("usage: murzak-mail-guard", err.getvalue())

    def test_cli_pause(self):
        self.assertEqual(self.main("pause", "Burst@Client.invalid", "--reason", "manual check"), 0)
        record = self.saved()["paused"][BURST]
        self.assertEqual((record["reason"], record["confirmed"]), ("manual check", True))
        self.assertEqual([m[0] for m in self.notices()], [[BURST]])

    def test_cli_pause_of_a_platform_sender_exits_1(self):
        self.assertEqual(self.main("pause", "admin@murzaktech.tech", "--reason", "x"), 1)
        self.assertIn("never paused", self.err.getvalue())
        self.assertEqual(self.fake.calls("x:Account/set"), [])

    def test_cli_status_prints_state_with_addresses_and_no_secrets(self):
        self.paused_record()
        self.assertEqual(self.main("status"), 0)
        self.assertIn(BURST, json.loads(self.out.getvalue())["paused"])
        for secret in SECRETS:
            self.assertNotIn(secret, self.out.getvalue())

    def test_cli_config_error_exits_1(self):
        self.env_path.write_text(env_text(SMTP_PASSWORD=None), encoding="utf-8")
        for argv in (("status",), ("unpause", BURST), ("pause", BURST, "--reason", "x")):
            self.assertEqual(self.main(*argv), 1, argv)
        self.assertIn("SMTP_PASSWORD", self.err.getvalue())

    def test_cli_run_config_error_writes_fail_status_to_default_dir(self):
        self.env_path.write_text(env_text(SMTP_PORT="abc"), encoding="utf-8")
        with unittest.mock.patch.object(guard, "DEFAULT_STATE_DIR", self.directory):
            self.assertEqual(self.main("run"), 1)
        self.assertEqual(self.status()["reason"], "guard run failed: ConfigError")
        self.assertFalse(self.state_path.exists())
        self.assertIn("SMTP_PORT", self.err.getvalue())

    def test_cli_run(self):
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)  # main reads the clock
        self.docker.stderr = "".join(line + "\n" for line in burst_lines(end=recent))
        with unittest.mock.patch.object(guard.subprocess, "run", self.docker), \
                unittest.mock.patch.object(guard.socket, "gethostbyname_ex", self.dns):
            self.assertEqual(self.main("run"), 0)
        self.assertIn(BURST, self.saved()["paused"])
        self.assertEqual(self.status()["pausedCount"], 1)

    def test_cli_pause_and_unpause_take_the_lock(self):  # R23
        fake = FakeFcntl()
        with unittest.mock.patch.object(guard, "fcntl", fake):
            self.assertEqual(self.main("pause", BURST, "--reason", "x"), 0)
            self.assertEqual(self.main("unpause", BURST), 0)
        self.assertEqual(fake.calls, [6, 6])


if __name__ == "__main__":
    unittest.main()
