# Shared-IP Mail Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A VPS job that pauses a client mailbox's outbound sending when it behaves like a compromised or bulk sender, watches 187.124.217.78 on blocklists, alerts through email plus the off-box GitHub watchdog, and makes the per-mailbox hourly cap real.

**Architecture:** One Python 3 stdlib script, `deploy/vps/bin/murzak-mail-guard`, run by a systemd timer every 5 minutes. It reads new lines from the Stalwart container's log, keeps rolling per-sender counters in a state file, pauses mailboxes through Stalwart's JMAP management API (`x:Account/set`), and writes an address-free status JSON file. Outer nginx serves that file, and the existing GitHub uptime watchdog polls it.

**Tech Stack:** Python 3.11-compatible stdlib (VPS has 3.12.3, local 3.11), `unittest`, systemd, nginx, GitHub Actions (bash).

**Spec:** `docs/superpowers/specs/2026-11-25-shared-ip-mail-guard-design.md`

## Global Constraints

- **Python:** stdlib only, no pip installs. The code must run on Python 3.11 (local tests) and 3.12 (VPS).
- **Test harness:** tests load the script exactly as `deploy/vps/test/mail_probe_test.py` loads `murzak-mail-probe`: `SourceFileLoader` plus `sys.dont_write_bytecode = True`. Run them with `python deploy/vps/test/mail_guard_test.py -v`. No network access in unit tests.
- **Config:** `/etc/murzak/mail-guard.env`, root, mode 600. **This one file holds the Stalwart credentials** (`STALWART_URL`, `STALWART_API_KEY`, `STALWART_AUTH`, `STALWART_API_USER`), because `/etc/murzak/stalwart-admin.env` does not exist on the VPS. `STALWART_URL=https://stalwart.cloud.murzaktech.tech` is reachable from the host.
- **State:** `/var/lib/murzak/mail-guard/state.json`. **Public status:** `/var/lib/murzak/mail-guard/status.json`, served at `https://murzaktech.tech/.well-known/murzak-mail-guard.json`.
- **Default thresholds** (env-overridable), all over a rolling 60 minutes:
  - `POLICY_BLOCKS=3` (amended 2026-11-28: the blocked recipients must also span at least 2 recipient domains, and the trigger pauses nobody when 3+ senders cross it in one run or an IP blocklist reads "listed"; see the spec)
  - `BOUNCE_MIN=10`, `BOUNCE_RATE=0.25`
  - `VOLUME_PER_HOUR=200`
  - `YOUNG_DAYS=14`, `YOUNG_VOLUME_PER_HOUR=60`
- **Default exempt senders** (alert-only, never paused): `admin@murzaktech.tech`, `alerts@murzaktech.tech`, `postmaster@murzaktech.tech`, and (amended 2026-11-28) every other address whose domain is exactly `GUARD_DOMAIN`; subdomains are not exempt.
- **Blocklist checks** run every 6th run (30 minutes).
  - IP `187.124.217.78` on: `zen.spamhaus.org`, `b.barracudacentral.org`, `bl.spamcop.net`, `dnsbl-1.uceprotect.net`.
  - Domain `murzaktech.tech` on `dbl.spamhaus.org`.
  - Answers: `127.255.255.x` is `unknown`, any other `127.x` is `listed`, NXDOMAIN is `clear`.
- **Caps:** none. Stalwart accounts have no per-mailbox cap (verified 2026-11-26, Task 9 branch B); the guard reads no cap settings (`MAIL_OUTBOUND_PER_HOUR`, `MAIL_OUTBOUND_YOUNG_PER_HOUR`, `CAP_PLATFORM` removed 2026-11-28).
- **Status file:** never contains an email address, i.e. no `@` anywhere in it.
- **Secrets:** never written to stdout, stderr, the journal, state.json or alert bodies.
- **Stalwart container:** find it by image `stalwartlabs/stalwart`, never by name.
- **Never auto-unpause.**
- **Hard stop:** do not change any server-wide Stalwart setting without the owner's explicit OK (Task 9).
- **Branch:** create `claude/mail-guard` from an up-to-date `origin/master` (`git fetch` first). Carry the spec and this plan onto it.

## Review Focus

1. **Docker log rotation or container recreation.** Rotation is json-file, 10 MB × 3. If the cursor is older than the oldest kept line, or Coolify recreated Stalwart under a new name, the guard reads what exists, never crashes, and finds the container by image. → Task 7 tests `test_cursor_older_than_log_reads_all_available` and `test_container_found_by_image_not_name`.
2. **Multi-recipient messages.** One message to 50 recipients counts as 50 recipients for the volume triggers, and bounces count per recipient. → Task 1 test `test_multi_recipient_counts_each_recipient`.
3. **Sender spelling.** `Sales@Client.CO.KE` and `sales@client.co.ke` are one sender, and an exempt address matches in any case. → Task 1 `test_sender_normalised_lowercase` and Task 2 `test_exempt_matches_case_insensitively`.
4. **Paused mailbox, queued retries.** Stalwart keeps retrying messages queued before the pause, so failures keep appearing. These must not create a second incident or a second alert email. → Task 4 `test_already_paused_sender_is_not_paused_again`.
5. **Stalwart API or log read fails mid-run.** The cursor does not advance past unprocessed lines, status becomes `fail` with a reason that contains no addresses, and the exit code is non-zero. → Task 7 `test_api_failure_keeps_cursor_and_fails_status`.

---

## File map

| File | Responsibility |
|---|---|
| `deploy/vps/bin/murzak-mail-guard` (create) | The whole guard. Sections: log parsing, counters, decisions, Stalwart API, blocklists, alerts and status, `run`, CLI. One file, following the `murzak-mail-probe` precedent. |
| `deploy/vps/test/mail_guard_test.py` (create) | Unit tests with fakes for the Stalwart API, SMTP, DNS and `docker logs` |
| `deploy/vps/test/fixtures/mail_guard/stalwart.log` (create) | Real Stalwart log lines captured live, with addresses replaced by `*.invalid` |
| `deploy/vps/systemd/murzak-mail-guard.service`, `.timer` (create) | 5-minute oneshot under `flock` |
| `deploy/vps/nginx/murzaktech.tech` (modify) | `location = /.well-known/murzak-mail-guard.json` in the 443 server block |
| `deploy/vps/README.md` (modify) | Install, env template, unpause runbook |
| `.github/workflows/uptime-watchdog.yml` (modify) | Check 6: mail guard status |
| `backend/services/email/stalwartProvision.js`, `stalwartClient.js`, their tests (modify, Task 9) | Real cap and young-mailbox cap |

---

### Task 1: Log parsing and rolling counters

**Files:**
- Create: `deploy/vps/bin/murzak-mail-guard` (parsing and counters sections only, plus a `main()` that exits 2 with usage)
- Create: `deploy/vps/test/fixtures/mail_guard/stalwart.log`
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Produces:
  - `Event`, a dataclass: `ts: datetime` (UTC, aware), `kind: str` (`"auth_queued"|"delivered"|"perm_fail"|"temp_fail"`), `queue_id: str`, `queue_name: str | None`, `sender: str` (lowercased), `recipients: list[str]` (lowercased), `code: int | None`, `details: str`
  - `PATTERNS: dict[str, str]`, which maps Stalwart event ids (`queue.authenticated-message-queued`, `delivery.delivered`, `delivery.message-rejected`, `delivery.dsn-perm-fail`, `delivery.dsn-temp-fail`) to `Event.kind`. This is the only place event wording lives.
  - `parse_line(line: str) -> Event | None`
  - `is_policy_block(code: int | None, details: str) -> bool`
  - `add_events(counters: dict, events: list[Event]) -> None`. `counters` is JSON-serialisable: `{sender: [[iso_ts, kind, n_recipients, policy_bool], ...]}`. Only remote-queue events whose `queue_id` was seen as `auth_queued` are kept, so the counters also hold `"_auth_queue_ids": {queue_id: iso_ts}`.
  - `prune(counters: dict, now: datetime, window: timedelta) -> None`
  - `sender_stats(counters: dict, sender: str, now: datetime) -> Stats`. `Stats` is a dataclass: `attempts, delivered, perm_fail, policy_blocks, recipients: int`.

- [ ] **Step 1: Capture the fixture.** On the VPS, take about 60 lines from `sudo docker logs --since 600h <stalwart>` that cover all five event ids, at least one `report` and one `local` queue line, an inbound `smtp.mail-from`, and the 2026-10-31 Gmail 550 5.7.26 rejection. Replace every real address with `*@*.invalid` (keep `gmail.com` as the recipient domain) and save them. Check with `grep -c '@' fixture` against `grep -c '\.invalid' fixture` that no real address remains.

- [ ] **Step 2: Write the failing tests.**
  - `test_parses_each_event_kind`: one fixture line per kind gives the expected `kind`, `queue_id`, `queue_name`, `sender`, `recipients` and `code`. The rejection line gives `code == 550`.
  - `test_unknown_line_returns_none`: an auth or EHLO line gives `None`.
  - `test_policy_block_detection`:
    - `(550, "…5.7.26 … unauthenticated")` is True.
    - `(421, "4.7.0 … blocked")` is True.
    - `(550, "5.1.1 user unknown")` is False.
    - `(250, "OK")` is False.
  - `test_only_authenticated_remote_counted`: report-queue, local-queue and inbound lines give no counter entries.
  - `test_multi_recipient_counts_each_recipient`: a queued message to 50 recipients gives `recipients == 50`.
  - `test_sender_normalised_lowercase`
  - `test_prune_drops_entries_older_than_window`: entries 61 minutes old are gone and entries 59 minutes old stay.

- [ ] **Step 3: Run and see them fail.** Run `python deploy/vps/test/mail_guard_test.py -v`. Expected: errors because `parse_line` and the rest are not defined.

- [ ] **Step 4: Implement** the Produces list. `parse_line` reads the leading ISO timestamp and the `(event.id)` token, then pulls `key = value` pairs with one regex that understands quoted strings and `[...]` lists.

- [ ] **Step 5: Run and see them pass.** Expected: all Task 1 tests pass.

- [ ] **Step 6: Commit.** Message: `feat(mail-guard): parse Stalwart delivery log into per-sender counters`.

### Task 2: Config and trigger decisions

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-guard` (config and decision sections)
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Consumes: `Stats` (Task 1)
- Produces:
  - `Config`, a dataclass with the Global Constraints defaults, plus:
    - `exempt: frozenset[str]`
    - `admin_emails: list[str]`
    - `alerts_from: str` (default `alerts@murzaktech.tech`)
    - `smtp_host: str`, `smtp_port: int = 465`, `smtp_user: str`, `smtp_password: str`
    - `stalwart_url`, `stalwart_key`, `stalwart_auth`, `stalwart_user`
    - `ip: str = "187.124.217.78"`, `domain: str = "murzaktech.tech"`
    - `cap_normal: int = 100`, `cap_young: int = 30`, `cap_platform: int = 500`
    - `state_dir: Path = /var/lib/murzak/mail-guard`
  - `load_config(path: Path) -> Config`. It reads `KEY=value` lines, ignores comments, and raises `ConfigError` (whose message never contains a value) when a required key is missing.
  - `is_exempt(sender: str, cfg: Config) -> bool`
  - `Trigger`, a dataclass: `name: str` (`"policy_blocks"|"bounce_surge"|"volume"|"young_volume"`), `detail: str` (counts only)
  - `decide(stats: Stats, created_at: datetime | None, cfg: Config, now: datetime) -> Trigger | None`

- [ ] **Step 1: Write the failing tests.**
  - `test_load_config_defaults_and_overrides`
  - `test_missing_required_key_raises_without_value`
  - `test_exempt_matches_case_insensitively`
  - For each trigger, a pair of tests on either side of the boundary:
    - policy blocks 2 → None, 3 → `policy_blocks`
    - bounces: perm_fail 10 with attempts 40 (25 %) → `bounce_surge`; perm_fail 10 with attempts 41 → None; perm_fail 9 with attempts 9 → None
    - recipients 199 → None, 200 → `volume`
    - a mailbox created 13 days ago with recipients 60 → `young_volume`; the same at 15 days → None
    - `created_at=None` is treated as not young
  - `test_policy_block_wins_when_several_fire`: the returned order is policy_blocks, then bounce_surge, then young_volume, then volume.

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement** the Produces list.
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit.** Message: `feat(mail-guard): config and pause triggers`.

### Task 3: Stalwart API and the pause lever (includes a live discovery step)

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-guard` (Stalwart API section)
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Consumes: `Config`
- Produces:
  - `StalwartApi(cfg: Config, opener=urllib.request.urlopen)`, with these methods:
    - `call(method_calls: list) -> list`. POSTs to `{url}/jmap` with `using: ["urn:ietf:params:jmap:core"]`. Raises `StalwartError` with the key scrubbed.
    - `find_account(address: str) -> dict | None`. Matches `emailAddress` or any `aliases` value, case-insensitively.
    - `set_permissions(account_id: str, value: dict) -> None`. Reads back afterwards and raises `StalwartError` on a mismatch.
  - `PAUSED_PERMISSIONS: dict`, the exact value found in Step 1
  - `paused_permissions(current: dict) -> dict`

- [ ] **Step 1: Live discovery** (owner approved a throwaway mailbox under `test.murzaktech.tech`).
  1. Run a scratch Node or Python snippet inside the platform container that has `STALWART_API_KEY` (name starts `m97a6sejlizhpmvk5b77dhib`). It creates the account `guardprobe` under domain `test.murzaktech.tech`.
  2. Try candidate permission values that turn off only `emailSend`, starting with `{"@type":"Custom","disabledPermissions":{"emailSend":true}}`, then the shapes `x:Role/get` suggests. Read each back.
  3. For the value that sticks, check that SMTP submission as `guardprobe` on port 465 is refused, and that a message sent from admin@ to guardprobe still arrives.
  4. Restore `{"@type":"Inherit"}` and confirm sending works again.
  5. **Keep `guardprobe`** for Tasks 8 and 9. It is deleted in Task 9.
  6. Write the working value into `PAUSED_PERMISSIONS`, with a comment giving the date and that it was verified live.
- [ ] **Step 2: Write the failing tests** against a fake opener that records requests:
  - `test_find_account_matches_alias_case_insensitive`
  - `test_set_permissions_reads_back_and_raises_on_mismatch`
  - `test_api_key_never_in_error_message`: the fake returns HTTP 500 with the key echoed in its body.
  - `test_bearer_and_basic_auth_headers`
- [ ] **Step 3: Run and see them fail.**
- [ ] **Step 4: Implement** the Produces list.
- [ ] **Step 5: Run and see them pass.**
- [ ] **Step 6: Commit.** Message: `feat(mail-guard): Stalwart API client and verified pause permission`.

### Task 4: Pause, unpause, incidents and state persistence

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-guard` (state and actions sections)
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Consumes: `StalwartApi`, `PAUSED_PERMISSIONS`, `paused_permissions` (Task 3); `Trigger` (Task 2)
- Produces:
  - `load_state(path: Path) -> dict`. A missing file returns `{"cursor": None, "counters": {}, "paused": {}, "incidents": [], "runs": 0}`.
  - `save_atomic(path: Path, obj: dict) -> None`. Writes a temp file in the same directory, then `os.replace`.
  - `send_mail(cfg: Config, to: list[str], subject: str, body: str, smtp_factory=smtplib.SMTP_SSL) -> None`. Logs in as `cfg.smtp_user`.
  - `pause(api, cfg, state, address: str, reason: str, now: datetime, mailer=send_mail) -> bool`. Returns False if the address is already paused. Otherwise it:
    1. saves the account's current `permissions` in `state["paused"][address] = {"previous": ..., "reason": ..., "at": iso}`
    2. sets the paused permissions
    3. appends the incident `{"id", "type": "pause", "address", "reason", "opened": iso, "alerted": None, "closed": None}`
    4. sends the pause notice to `address`
  - `unpause(api, state, address: str, actor: str, now: datetime) -> None`. Restores `previous` and closes the incident with `closed_by=actor`. Raises `GuardError` if the address is not paused.
  - `PAUSE_NOTICE_SUBJECT = "Sending from your mailbox has been paused"`
  - The notice body says that sending is paused because of unusual activity, that receiving still works, and to contact support@murzaktech.tech. It contains no thresholds.

- [ ] **Step 1: Write the failing tests** using fake API and SMTP:
  - `test_pause_saves_previous_permissions_and_notifies_mailbox`
  - `test_already_paused_sender_is_not_paused_again`: returns False, no second incident, no second email
  - `test_unpause_restores_saved_permissions_exactly`
  - `test_unpause_unknown_address_raises`
  - `test_save_atomic_never_leaves_partial_file`: patch `os.replace` to raise, and the original file is unchanged
  - `test_state_round_trip`
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement** the Produces list.
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit.** Message: `feat(mail-guard): pause/unpause with saved permissions and incidents`.

### Task 5: Blocklist checks

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-guard` (blocklist section)
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Produces:
  - `IP_LISTS = ("zen.spamhaus.org", "b.barracudacentral.org", "bl.spamcop.net", "dnsbl-1.uceprotect.net")`
  - `DOMAIN_LISTS = ("dbl.spamhaus.org",)`
  - `dnsbl_lookup(query: str, resolve=socket.gethostbyname_ex) -> str` returns `"listed"|"clear"|"unknown"`:
    - `socket.gaierror` NXDOMAIN (EAI_NONAME) gives `clear`
    - any other resolver error gives `unknown`
    - all answers in `127.255.255.0/24` give `unknown`
    - any other `127.0.0.0/8` answer gives `listed`
  - `check_blocklists(cfg: Config, resolve=...) -> dict[str, str]`, keyed by list name. It reverses the IPv4 octets for the IP lists.

- [ ] **Step 1: Write the failing tests:**
  - `test_reversed_ip_query`: `78.217.124.187.zen.spamhaus.org` is queried
  - `test_nxdomain_is_clear`
  - `test_refused_answer_is_unknown_not_listed`: `127.255.255.254`
  - `test_real_listing_is_listed`: `127.0.0.2`
  - `test_timeout_is_unknown`
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit.** Message: `feat(mail-guard): DNS blocklist checks`.

### Task 6: Alerts and public status

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-guard` (alerts and status section)
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Consumes: state shape (Task 4), blocklist dict (Task 5), `send_mail` (Task 4)
- Produces:
  - `build_status(state: dict, blocklists: dict[str, str], error: str | None, now: datetime) -> dict` gives `{"state": "ok"|"warn"|"fail", "checkedAt": iso, "pausedCount": int, "blocklists": {...}, "reason": str | None}`. It returns:
    - `fail` if `error` is set or any list is `listed`
    - `warn` if any list is `unknown` or `pausedCount > 0`
    - `ok` otherwise
  - `alerts_due(state: dict, blocklists: dict, error: str | None, now: datetime) -> list[Alert]`. `Alert` is a dataclass: `key: str, subject: str, body: str`. Alerts are due for:
    - a new incident (`alerted is None`)
    - a newly listed blocklist (key `bl:<name>`)
    - a run error (key `error`)
    - an exempt sender that crossed a trigger (key `exempt:<address>:<trigger>`). `run` records these each run in `state["exempt_hits"] = {address: trigger_name}`, replacing the previous run's value.
    - each open incident or listing, again every 24 h

    The last-sent time per key is stored in `state["alerts"]`.
  - `send_alerts(cfg, state, alerts, now, mailer=send_mail) -> None`. Sends one email per alert to `cfg.admin_emails` and records the times.

- [ ] **Step 1: Write the failing tests:**
  - `test_status_has_no_at_sign`: state holds paused addresses and incidents, yet `"@" not in json.dumps(status)`
  - `test_status_fail_on_listing_or_error_warn_on_unknown_or_paused`
  - `test_one_alert_per_incident_then_daily_reminder`: runs at 0 min, 5 min and 24 h 1 min send 1, 0 and 1 alerts
  - `test_exempt_trigger_alerts_but_records_no_pause`
  - `test_alert_body_contains_no_secrets`: neither the API key nor the SMTP password appears
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit.** Message: `feat(mail-guard): alerts with dedupe and address-free status`.

### Task 7: `run` orchestration, log reading and the CLI

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-guard` (log reader, `run`, `main`)
- Test: `deploy/vps/test/mail_guard_test.py`

**Interfaces:**
- Consumes: everything above
- Produces:
  - `find_stalwart_container(runner=subprocess.run) -> str`. Runs `docker ps --filter ancestor=stalwartlabs/stalwart --format {{.Names}}`, also accepting any `stalwartlabs/stalwart:*` tag via `docker ps --format '{{.Names}} {{.Image}}'`. Raises `GuardError` if none is found.
  - `read_log(container: str, since: datetime, runner=subprocess.run) -> list[str]`. Runs `docker logs --since <iso> <container>` and returns stdout and stderr lines merged.
  - `run(cfg, state_path, status_path, now, api, runner, resolve, mailer) -> int`. It:
    1. sets cursor = `state.cursor` or `now - 60 min`
    2. reads the log, parses it, and calls `add_events`, then `prune`
    3. for each non-exempt sender over a trigger, calls `pause`; for each exempt sender over a trigger, queues an exempt alert
    4. runs `check_blocklists` when `runs % 6 == 0`, otherwise reuses the last result
    5. calls `alerts_due`, then `send_alerts`
    6. sets the cursor to the newest parsed timestamp, increments `runs`, and saves the state and status atomically

    On any exception after step 1, it keeps the old cursor, writes a `fail` status whose reason is the exception class plus a scrubbed message, and returns 1. Otherwise it returns 0.
  - `main(argv) -> int` with subcommands:
    - `run`
    - `status`: prints state as JSON, including addresses
    - `pause <address> --reason <text>`
    - `unpause <address>`: actor = `SUDO_USER` or `USER`

    Every subcommand reads `--config` (default `/etc/murzak/mail-guard.env`). It exits 2 on usage errors and 1 on `GuardError`, `ConfigError` or `StalwartError`.

- [ ] **Step 1: Write the failing tests** using fake runner, API, resolver and mailer, and the Task 1 fixture as the log:
  - `test_run_pauses_sender_from_fixture_burst`: a synthetic burst of 3 Gmail 5.7.x rejections from `burst@client.invalid` pauses that sender and sends one notice and one admin alert
  - `test_exempt_admin_burst_alerts_without_pause`
  - `test_cursor_advances_to_newest_line`
  - `test_first_run_reads_last_60_minutes`
  - `test_cursor_older_than_log_reads_all_available`
  - `test_container_found_by_image_not_name`
  - `test_api_failure_keeps_cursor_and_fails_status`
  - `test_blocklists_only_every_sixth_run`
  - `test_cli_unpause_records_actor`
  - `test_cli_usage_error_exits_2`
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement** the Produces list.
- [ ] **Step 4: Run the full file and see it pass.** Run `python deploy/vps/test/mail_guard_test.py -v`. Expected: every test passes.
- [ ] **Step 5: Commit.** Message: `feat(mail-guard): run loop, docker log reader and CLI`.

### Task 8: Deploy on the VPS and serve the status

**Files:**
- Create: `deploy/vps/systemd/murzak-mail-guard.service`. It is `Type=oneshot` and runs `ExecStart=/usr/bin/flock -n /run/murzak-mail-guard.lock /usr/local/bin/murzak-mail-guard run`.
- Create: `deploy/vps/systemd/murzak-mail-guard.timer`, with `OnBootSec=2min`, `OnUnitActiveSec=5min` and `Persistent=true`.
- Modify: `deploy/vps/nginx/murzaktech.tech`. In the 443 block, before `include …murzak-app-proxy.conf`, add:
  ```nginx
  location = /.well-known/murzak-mail-guard.json {
      alias /var/lib/murzak/mail-guard/status.json;
      default_type application/json;
      add_header Cache-Control "no-store";
  }
  ```
- Modify: `deploy/vps/README.md`. Add a "Mail guard" section with:
  - install commands
  - an env template with every key name and **no values**
  - how to read `status`
  - the unpause runbook
  - a note that pausing leaves receiving and webmail working

- [ ] **Step 1: Install.** Copy the script to `/usr/local/bin/murzak-mail-guard` (mode 755) and the units to `/etc/systemd/system/`. Create `/var/lib/murzak/mail-guard` (mode 750, root). Write `/etc/murzak/mail-guard.env` (mode 600):
  - Copy the Stalwart values from the platform container's environment over stdin, never through the command line.
  - Create an app password for `alerts@murzaktech.tech` as the SMTP credential.
  - Set `ADMIN_EMAILS` from the backend's `ADMIN_EMAILS`.
- [ ] **Step 2: Dry run.** Run `sudo murzak-mail-guard run` once by hand. Expected: exit 0, and `status.json` has `"state":"ok"` or `"warn"`, with blocklists `clear` (or `unknown`). Then check `sudo grep -c '@' /var/lib/murzak/mail-guard/status.json` gives `0`.
- [ ] **Step 3: Live pause check** on `guardprobe@test.murzaktech.tech` from Task 3:
  1. Run `sudo murzak-mail-guard pause guardprobe@test.murzaktech.tech --reason live-check`. SMTP send as guardprobe is refused, mail to it still arrives, and the pause notice is in its inbox.
  2. Run `sudo murzak-mail-guard unpause guardprobe@test.murzaktech.tech`. Sending works again.
  3. Each step is visible in `status`.
- [ ] **Step 4: Serve the status.**
  1. Back up the live vhost.
  2. Install the edited vhost, then run `sudo nginx -t && sudo systemctl reload nginx`.
  3. Check that `curl -s https://murzaktech.tech/.well-known/murzak-mail-guard.json` returns the JSON, and that `curl -s https://murzaktech.tech/ | grep -c "Murzak Technologies"` is still ≥ 1.
- [ ] **Step 5: Enable the timer.** Run `sudo systemctl enable --now murzak-mail-guard.timer`. After 6 minutes, `journalctl -u murzak-mail-guard -n 20` shows a clean run, and `checkedAt` in the public JSON is under 6 minutes old.
- [ ] **Step 6: Commit.** Message: `feat(mail-guard): systemd timer, nginx status endpoint, runbook`.

### Task 9: Make the hourly cap real

**Files:**
- Modify: `backend/services/email/stalwartProvision.js`, `backend/services/email/stalwartClient.js`
- Modify: their tests under `backend/test/` (find the ones covering `setOutboundLimit` with `grep -rln setOutboundLimit backend/test`)
- Modify (branch A only): `deploy/vps/bin/murzak-mail-guard`, adding `raise_matured_caps`

**Interfaces:**
- Branch A produces (guard): `raise_matured_caps(api, cfg, state, now) -> list[str]`. For accounts older than `YOUNG_DAYS` whose cap is still `cap_young`, it sets the cap to `cap_normal`, skipping exempt senders. `run` calls it once per hour (`runs % 12 == 0`).
- Branch A produces (backend): `stalwartProvision` sets `cap_young` (env `MAIL_OUTBOUND_YOUNG_PER_HOUR`, default 30) at creation instead of `MAIL_OUTBOUND_PER_HOUR`.

- [ ] **Step 1: Live test** on `guardprobe`:
  1. Send `x:Account/set` with `{outboundRateLimit:{perHour:3}}`.
  2. Read the account back. Does the property exist?
  3. Send 4 messages from guardprobe to admin@. Is the 4th refused or held?
  4. Record the outcome in the spec's Constraints section.
- [ ] **Step 2a, if the cap is stored and enforced (branch A):**
  1. Write failing tests:
     - backend: `provision sets young cap 30 by default` and `MAIL_OUTBOUND_YOUNG_PER_HOUR overrides`
     - guard: `test_matured_mailbox_raised_to_normal_cap` and `test_exempt_and_young_untouched`
  2. Implement them and run both suites:
     - `cd backend && npm test`
     - `python deploy/vps/test/mail_guard_test.py -v`
  3. Set admin@ and alerts@ to 500/h through the API, then read them back.
- [ ] **Step 2b, if the property is rejected, ignored or not enforced (branch B):**
  1. Write failing tests asserting provisioning no longer calls `setOutboundLimit`, and remove `outboundPatch` and `setOutboundLimit` from `stalwartClient.js` and its mock.
  2. **STOP and ask the owner.** Present the exact server-wide Stalwart outbound throttle you would set (keyed by authenticated sender at `cap_normal`/h, with exempt senders at `cap_platform`/h), and how to revert it. Do not apply it until the owner says yes.
  3. With a yes, apply it, then repeat the 4-message test with the throttle temporarily set to 3 to confirm it works, and restore the real value.
- [ ] **Step 3: Delete `guardprobe`** and confirm `x:Account/get` no longer lists it.
- [ ] **Step 4: Commit.** Message: `fix(mail): enforce the per-mailbox hourly cap (verified live)`.

### Task 10: Watchdog check

**Files:**
- Modify: `.github/workflows/uptime-watchdog.yml`. Add "6. Mail guard" after the certificate check, in the existing `fail` / `/tmp/failures.txt` style.

**Interfaces:**
- Consumes: the public status JSON from Tasks 6 and 8

- [ ] **Step 1: Add the check.** Curl the status URL with `--max-time 25`, then:
  - **Fail** on any of these: a non-200 response; unparseable JSON (`jq`); `checkedAt` older than 20 minutes ("mail guard has stopped running"); `state == "fail"` (include `reason`); any blocklist `listed` (name the list).
  - **Warn** with `::warning::` on `unknown` lists and on `pausedCount > 0`.
  - **Mirror** the `/api/health/deep` 404 rule: a 404 is a warning, so merging before deploy never pages anyone.
- [ ] **Step 2: Test each path locally.** Run the step's bash against `printf`'d fixtures: fresh ok, stale, fail, listed, and 404. Each gives the expected `fail` line or warning.
- [ ] **Step 3: Commit.** Message: `ci(watchdog): fail when the mail guard is stale, failing, or the IP is listed`.
- [ ] **Step 4: Push and run it** (only once the owner has OK'd pushing). Run `gh auth refresh -s workflow` first, because pushes that touch workflows are rejected without that scope. Then trigger it with `gh workflow run uptime-watchdog.yml`. Expected: a green run whose log contains `ok: mail guard`.
