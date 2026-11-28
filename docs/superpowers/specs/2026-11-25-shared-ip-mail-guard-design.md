# Shared-IP mail guard: design

Date: 2026-11-25. Status: awaiting approval.

## Why

Every Murzak mailbox, platform and client alike, sends from one IP,
187.124.217.78 (`stalwart.cloud.murzaktech.tech`). Domain reputation is per
domain, but IP reputation is shared. One client with a hacked mailbox or a bulk
mailing list can get that IP blocklisted, and then mail from every client lands
in spam, including admin@murzaktech.tech's password resets and invoices.

No client mail domains exist yet (live Stalwart holds only `murzaktech.tech` and
`test.murzaktech.tech`), so this lands before the first client, not after an
incident.

Authentication is already correct. Google's DMARC reports for 23 to 24 Nov show
SPF, DKIM (rsa) and DMARC passing for every message, and DMARC is now
`p=quarantine`. This design is about keeping the IP clean, not about
authentication.

## Goals

1. **Auto-pause.** Within about 5 minutes, stop a client mailbox's outbound
   sending when it behaves like a compromised account or a bulk sender. Receiving
   and webmail keep working.
2. **Alert.** Tell the owner on a pause, and when the IP is blocklisted, through
   a channel that still works if the IP itself is blocklisted.
3. **Blocklist watch.** Check 187.124.217.78 against the main blocklists
   regularly.
4. **A working hourly cap.** Every client mailbox has an hourly send cap that the
   server actually enforces, and new mailboxes get a lower one. *Not met as of
   2026-11-28: see Constraints.*

## Non-goals

- Routing client mail through a relay or IP pool (Mailgun etc.). Revisit when
  client volume grows.
- Scanning message content, filtering inbound spam, defending against login
  brute force.
- A portal or admin UI for pause status. Unpausing is a VPS command in v1.
- Monitoring each client domain's own reputation (Postmaster, DMARC reports).

## Anti-goals

These would make it a failure even if it technically works:

- **Pausing a legitimate small business during normal use.** Thresholds sit well
  above what an SMB mailbox sends.
- **Ever auto-pausing a platform sender.** Every address at exactly
  murzaktech.tech (admin@, alerts@, postmaster@ and any other; amended
  2026-11-28), any account holding one of them as an alias, and Stalwart's own
  DMARC/TLS report senders, are alert-only. Subdomains such as
  test.murzaktech.tech are customers' and are not exempt.
- **Alert storms.** One alert per incident, plus a daily reminder while it is
  unresolved.
- **Putting client addresses in anything public.** The public status file holds
  only state and counts.
- **The guard dying silently.** A stale status file is itself a failure the
  off-box watchdog reports.

## Constraints (verified live 2026-11-25)

- **Stalwart v0.16.27, free edition.** `x:Metric` and `x:Trace` are
  Enterprise-only (forbidden). `x:Log/get` answers "No log tracers configured".
  There is no webhook object.
- **Stalwart's container log has every field needed.** Lines such as
  `queue.authenticated-message-queued`, `delivery.delivered`,
  `delivery.message-rejected` and `delivery.dsn-perm-fail` carry `from`, `to`,
  `queueId`, `queueName` (`remote` / `local` / `report`), `code` and `details`.
- **The live Account object has no `outboundRateLimit` property.** Its
  properties are: name, domainId, credentials, createdAt, memberGroupIds,
  memberTenantId, roles, permissions, quotas, aliases, externalId, description,
  locale, timeZone, encryptionAtRest, usedDiskQuota, emailAddress, id.
  *Outcome of the live test (2026-11-26):* setting it is refused
  (`invalidPatch: Invalid property`) and it reads back as null, so nothing was
  sent to test enforcement. **No per-mailbox hourly cap exists.** The call and its
  setting (`MAIL_OUTBOUND_PER_HOUR`) were removed from the backend.
- **Creating an account needs a top-level `"@type": "User"`** (verified live
  2026-11-26). `{name, domainId, credentials, quotas}` plus the type succeeds;
  without it the create fails.
- **Rate limits are server objects** (read-only check 2026-11-28):
  `x:MtaInboundThrottle` holds two entries (5 per second per client IP; 25 per
  hour per sender domain and recipient), `x:MtaOutboundThrottle` is empty. Neither
  existing entry caps a mailbox's hourly total.
- **Accounts carry `permissions` (`{"@type":"Inherit"}`) and `createdAt`.** The
  "User" role includes an `emailSend` permission, which is the natural pause
  lever. The exact JSON to switch one permission off for one account is
  unverified.
- **Spamhaus refuses public resolvers.** It returns `127.255.255.254` through
  Google DNS, but the VPS's own resolver gets real answers, so blocklist checks
  run on the VPS.
- **Precedent for VPS jobs:** Python 3 stdlib scripts in `deploy/vps/bin`
  (`murzak-mail-probe`, `murzak-mail-link`), systemd timers in
  `deploy/vps/systemd`, tests in `deploy/vps/test/*_test.py`, and root-only
  config at `/etc/murzak/stalwart-admin.env`. The host has `python3`, `jq` and
  Node 18.
- **The off-box watchdog** (`.github/workflows/uptime-watchdog.yml`, every 10
  minutes) already turns failures into one GitHub issue. Pushing workflow changes
  needs `gh auth refresh -s workflow`.

## Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A** | **A VPS timer reads Stalwart's container log, counts per mailbox, and pauses through the Stalwart API** | Uses data proven present today and follows the bench-runner and mail-probe pattern. Depends on log-line wording, which a Stalwart upgrade could change. | **Chosen** |
| B | Turn on a Stalwart log tracer and query `x:Log` from a backend sweep | Fits the backend's test suite, but the query format is unproven until a tracer is switched on | Not chosen |
| C | Stalwart event webhooks to the backend | Real-time, but no webhook object exists in this version | Ruled out |
| D | Relay all client mail through Mailgun | Removes the shared-IP risk entirely, but costs per message and changes every client's SPF | Later, not now |

The owner picked **A** on 2026-11-25, with **auto-pause plus alert** rather than
alert-only.

## Design

### Parts

1. **`deploy/vps/bin/murzak-mail-guard`**: Python 3, stdlib only.
   Subcommands:
   - `run`: what the timer calls.
   - `status`: prints current state, including paused mailboxes with their
     addresses (root only).
   - `unpause <address>`
   - `pause <address> --reason <text>`: manual pause.
2. **`deploy/vps/systemd/murzak-mail-guard.{service,timer}`**: runs every 5
   minutes, guarded by `flock` so runs never overlap.
3. **Config `/etc/murzak/mail-guard.env`** (root, 600): thresholds, exempt
   addresses, alert recipients, and the alerts@ SMTP login. Stalwart API
   credentials come from the existing `/etc/murzak/stalwart-admin.env`.
4. **State `/var/lib/murzak/mail-guard/state.json`**: log cursor, rolling
   per-mailbox counters, open incidents, and each paused mailbox's **previous**
   `permissions` value so an unpause restores it exactly.
5. **Public status `/var/lib/murzak/mail-guard/status.json`**, served by the outer
   nginx at `https://murzaktech.tech/.well-known/murzak-mail-guard.json`. It holds
   `{state: ok|warn|fail, checkedAt, pausedCount, blocklists: {name: listed|clear|unknown}}`
   and **no addresses**.
6. **Watchdog check** added to `uptime-watchdog.yml`. It fails if the status file
   is older than 20 minutes (the guard is dead), `state` is `fail`, or any
   blocklist is `listed`. It folds into the existing single issue.

### Each run

1. **Read new log.** Run `docker logs --since <cursor> <stalwart container>`.
   Find the container by image `stalwartlabs/stalwart`, not by name, because
   Coolify suffixes names. On the first run, read the last 60 minutes. Advance
   the cursor to the last line's timestamp.
2. **Attribute.** Count only `queueName = "remote"` deliveries whose sender
   authenticated (seen in `queue.authenticated-message-queued`). This leaves out
   inbound mail, local delivery and Stalwart's `report` queue. Per sender, per
   rolling 60 minutes, track:
   - attempts
   - delivered
   - permanent failures (5xx)
   - **policy blocks**: rejections whose code or details show a spam or policy
     block, such as `5.7.x`, `4.7.x` deferrals from Gmail, Outlook or Yahoo, or
     "blocked", "spam" or "unauthenticated" in the details
3. **Decide.** Pause a non-exempt mailbox when any trigger fires. These are the
   builder's starting values, all tunable in the env file:

   | Trigger | Default |
   |---|---|
   | Policy blocks | ≥ 3 blocked messages in 60 min **and** blocked recipients in ≥ 2 distinct recipient domains (amended 2026-11-28). Not applied when 3 or more non-exempt senders cross it in one run, or an IP blocklist last read "listed": that is the shared IP being blocked, so nobody is paused for it and one alert (daily reminder) names the senders |
   | Bounce surge | ≥ 10 permanent failures **and** ≥ 25 % of attempts, in 60 min |
   | Volume | ≥ 200 external recipients in 60 min (chosen to sit above a 100/h cap; no such cap is applied today, so this is the only hourly volume limit for mailboxes 14 days or older) |
   | Young-mailbox volume | Mailbox under 14 days old (`createdAt`): ≥ 60 recipients in 60 min |

   An exempt (platform) sender that crosses a trigger is **alerted, never
   paused**. Exempt: the platform senders above, every address whose domain is
   exactly `GUARD_DOMAIN` (murzaktech.tech), anything in `EXEMPT_SENDERS`, and
   accounts holding any of these or the Admin role.

   After a person unpauses a mailbox, mail queued at or before the unpause never
   counts toward a trigger again (the queue keeps retrying it for days), so the
   unpause is not undone by the next run.
4. **Pause.**
   1. Save the mailbox's current `permissions`.
   2. Set `emailSend` off for that account through `x:Account/set`.
   3. Read it back to confirm.
   4. Record the incident.
   5. Send the pause notice to the paused mailbox itself (it can still
      receive), saying that sending is paused and to contact support.
5. **Blocklists**, every 30 minutes (every 6th run), for 187.124.217.78:
   - `zen.spamhaus.org`
   - `b.barracudacentral.org`
   - `bl.spamcop.net`
   - `dnsbl-1.uceprotect.net`

   Also check `murzaktech.tech` on `dbl.spamhaus.org`. Read the answers as:
   - `127.255.255.x`: **unknown** (the query was refused). This is a warning,
     never "listed".
   - Any other `127.x`: **listed**.
   - NXDOMAIN: **clear**.
6. **Alert** on a new incident, a new listing, a guard error, or as the 24-hour
   reminder for an open one:
   - Email from alerts@murzaktech.tech to `ADMIN_EMAILS`, over Stalwart
     submission on port 465.
   - The public status file updates in the same run, so the off-box watchdog
     raises a GitHub issue even when the email lands in spam.
7. **Write** `state.json` and `status.json` atomically (temp file, then rename).

### Unpause

`murzak-mail-guard unpause <address>` restores the saved `permissions`, reads
it back, closes the incident and logs who ran it. v1 has no automatic unpause:
a person looks first.

### Making the hourly cap real (goal 4)

**Outcome (2026-11-28):** step 1 failed on the live server, so step 3 applies. The
dead property is removed from the backend. The server-wide throttle is written up
as a proposal for the owner and **has not been applied**, so no hourly cap is
enforced yet, including for admin@ and alerts@ (step 4). The original plan:

1. Test on a throwaway mailbox under `test.murzaktech.tech` whether
   `x:Account/set` accepts `outboundRateLimit`, and whether Stalwart then
   actually refuses the 101st message in an hour.
2. **If it works:** keep the provisioning code. Add a lower cap (30/h) for the
   first 14 days, raised to the normal cap by the guard once `createdAt` is
   older than 14 days.
3. **If it doesn't:** remove the dead property from `stalwartProvision.js` and
   its client. Set the cap as Stalwart's server-wide outbound throttle keyed by
   authenticated sender, with platform senders exempt. **This changes a
   server-wide Stalwart setting, so the builder must get the owner's OK before
   applying it.** The young-mailbox ramp is then enforced only by the guard's
   young-mailbox trigger.
4. Either way, give admin@ and alerts@ an explicit generous cap (500/h), since
   today they have none.

### Testing

- **Unit tests** (`deploy/vps/test/mail_guard_test.py`): run against fixture log
  lines captured from the live Stalwart log and redacted. Cover:
  - attribution, including that `report`, `local` and inbound lines are ignored
  - each trigger, plus the exempt-sender rule
  - rolling-window expiry
  - cursor advance and restart
  - DNSBL answer parsing, including `127.255.255.254` as unknown
  - incident dedupe and the 24-hour reminder
  - restoring the saved permissions on unpause
  - status.json never containing an `@`
- **Live check before enabling the timer**, on a throwaway mailbox under
  `test.murzaktech.tech`:
  1. Pause it, then confirm an SMTP send is refused and an inbound message
     still arrives.
  2. Unpause it, then confirm sending works.
  3. Delete the mailbox.
- **Watchdog:** after the timer runs, confirm the status URL serves fresh JSON.
  Then stop the timer for over 20 minutes (or point the check at a stale fixture)
  and confirm the watchdog flags it.

## Calls made by the designer (not discussed with the owner)

- Python 3 stdlib, `deploy/vps/bin`, and a systemd timer every 5 minutes,
  matching `murzak-mail-probe` and the bench runner.
- The trigger values in the table above.
- The pause lever is the per-account `emailSend` permission, keeping receiving
  and webmail working.
- The pause notice goes to the paused mailbox itself, not the order's customer
  email, so the guard doesn't need Frappe.
- Alerts go by email from alerts@ to `ADMIN_EMAILS`, and through the existing
  GitHub watchdog via a public, address-free status file.
- Manual unpause only in v1.
- Blocklist set and the 30-minute cadence (Barracuda and UCEPROTECT throttle
  frequent queries).

## Left to the builder

- The exact `x:Account/set` JSON to turn off `emailSend` for one account. Verify
  it live with the read-back.
- The exact log-line patterns. Build them from real captured lines and keep them
  in one table so a Stalwart upgrade is a one-place fix.
- The nginx `location` for the status file and the watchdog step's code.
- Docker log retention on the host (json-file rotation), so the cursor can't
  point past what is kept. On restart, fall back to the last 60 minutes.
