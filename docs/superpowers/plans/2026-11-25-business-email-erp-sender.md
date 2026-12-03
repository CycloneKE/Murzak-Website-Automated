# Business Email as ERP/POS Sender: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A customer with live Business Email and a Murzak ERP/POS site sends that site's mail as `accounts@theirdomain`, with replies landing in the owner's inbox, with no manual setup.

**Architecture:** A host-side reconcile script (`murzak-mail-link`) compares what each tenant site should send as with what it does send as, creates the alias and an ERP-only credential in Stalwart, and writes the site's Email Account through `murzak-shop-mail`. `murzak-bench-runner` runs it every pass; `murzak-bench-provision` runs it for each new site.

**Tech Stack:** Python 3 standard library only (`murzak-mail-link`, `murzak-mail-probe`, all tests with `unittest`); bash for the existing host scripts; Stalwart JMAP management API; Frappe REST and bench Python.

**Spec:** `docs/superpowers/specs/2026-11-25-business-email-erp-sender-design.md` (read it too, including its amendments).

## Global Constraints

- No mail password or Stalwart key passes through the app container or is stored in any doctype it reads. The ERP secret goes only into the customer site's Email Account.
- Never use or change the owner's own login password.
- Never switch a site to a customer domain unless `mailSetup.state == "live"`.
- A site only ever sends as a domain whose Stalwart domain belongs to that account's own order.
- A customer's own default outgoing Email Account is never replaced.
- Nothing here may block or fail an ERP/POS build or the runner.
- Only `*.erp.murzaktech.tech` sites carrying `murzak_web_account` in `site_config.json` are touched.
- Sender address `accounts@<mail domain>`; display name `mailSetup.businessName`.
- SMTP: `MAIL_HOST`, port from `MAIL_SMTP_PORT` (default `465`, implicit TLS; any other port STARTTLS). Port 587 timed out on the live server (`docs/runbooks/email-hosting.md`).
- Passwords travel on stdin, never in a command line or sudo environment, and are never logged.
- Files under `deploy/vps/bin/` keep LF endings (already in `.gitattributes`).
- Tests run with `python deploy/vps/test/<file>.py -v` on Windows, `python3` on the VPS. There is no CI for host scripts, `jq` and `python3` are absent on the dev box, and its WSL distro is broken, so new tests must be Python and must not need either. A test that shells out to bash takes `BASH_BIN` or `shutil.which("bash")` (a bare `"bash"` on Windows can resolve to the broken WSL one).

## Decisions made in planning

- `murzak-mail-link` is Python, not bash: it is mostly rules, and needs tests.
- The Email Account is named after the business (Frappe shows the account name as the sender). Ours are recognised by the state file and the shared sender address, not by a fixed name.
- Sites and owners come from the `murzak_web_account` stamp in `site_config.json`, as `murzak-shop-lifecycle` does, not from a Provisioning Job query.
- The `accounts@` alias stays after fallback. A customer later adding a real `accounts` mailbox is not specially handled.
- The optional portal line is left out.

## Review Focus

1. The site's SMTP test or Stalwart fails on every 90s pass: ERP credentials must not pile up; the new one is deleted and the site waits 30 minutes. (Task 5)
2. Owner resets their mailbox password and the server drops the ERP credential with it (the Node client's `passwordPatch` replaces the whole `credentials` map): the next pass notices and recreates it. (Tasks 1, 5)
3. Business name with quotes, angle brackets, newlines, or equal to an existing Email Account name: it is cleaned, and an account with a different address is never overwritten. (Tasks 2, 3)
4. Two orders name the same domain: only the order that owns the Stalwart domain gets it; the other site falls back. (Task 5)
5. State file missing or corrupt: the sweep still runs and never treats a sender it cannot prove is ours as ours. (Tasks 4, 5)

## File Structure

| File | Responsibility |
|---|---|
| `deploy/vps/bin/murzak-mail-probe` (new) | One-off live check of the Stalwart operations the design needs |
| `deploy/vps/bin/murzak-shop-mail` (modify) | All Frappe-side Email Account reads and writes |
| `deploy/vps/bin/murzak-mail-link` (new) | Decision rules, Stalwart adapter, state file, sweep |
| `deploy/vps/test/mail_probe_test.py`, `shop_mail_test.py`, `mail_link_test.py` (new) | Tests |
| `deploy/vps/test/fixtures/stalwart/*.json` (new) | Request/response shapes recorded by the probe |
| `deploy/vps/bin/murzak-bench-runner`, `murzak-bench-provision`, `deploy/vps/README.md` (modify) | Wiring and install table |
| `docs/runbooks/business-email-erp-sender.md` (new) | Install and live verification |

---

### Task 1: Prove Stalwart can do it (go/no-go gate)

**Needs the owner:** root on the VPS, and a yes before running it, because it creates and deletes a throwaway domain and mailbox on the live mail server. Tasks 2 and 3 may proceed while waiting; Task 4 may not.

**Files:**
- Create: `deploy/vps/bin/murzak-mail-probe`, `deploy/vps/test/mail_probe_test.py`
- Create after the run: `deploy/vps/test/fixtures/stalwart/*.json`, `docs/superpowers/specs/2026-11-25-stalwart-probe-results.md`

**Interfaces:**
- Consumes: `/etc/murzak/stalwart-admin.env` (mode 600): `STALWART_URL`, `STALWART_API_KEY`, `STALWART_AUTH=bearer|basic`, `STALWART_API_USER` (basic only), `MAIL_HOST`, `MAIL_SMTP_PORT` (default 465). Env override `MURZAK_STALWART_ENV`.
- Produces: a JSON report on stdout `{"steps": [{"name", "ok", "request", "response", "note"}], "gate": "pass"|"fail"}`; `redact(obj, secrets: list[str])`.

Probe steps, each recorded with the exact request that worked:

1. `domain`: create `mailprobe.invalid` with no automatic DNS or DKIM management (it must not touch real DNS).
2. `account`: create mailbox `owner` with a generated password.
3. `alias`: add `accounts` to it without removing existing aliases. Candidates in order: patch `aliases/<n>`; index map `aliases: {"0": {...}}`; field `enabled` then `enable`.
4. `credential`: as the admin, create an app password on that account described `murzak-erp:probe`. Candidates: `x:AppPassword/set` with `accountId`; then an `AppPassword` entry in the account's `credentials` through `x:Account/set`. Record how the secret is obtained, how credentials are listed, and how one is deleted.
5. `submit`: SMTP over TLS, AUTH as `owner@mailprobe.invalid` with that secret, `MAIL FROM` and header From `accounts@mailprobe.invalid`, to `owner@`.
6. `password_reset`: apply the same patch as `passwordPatch` in `backend/services/email/stalwartClient.js`, then record whether the app password and alias survived.
7. `revoke`: delete the app password; the same SMTP AUTH must now fail.
8. `cleanup`: delete account and domain; runs even when earlier steps failed.

`gate` is `pass` only if steps 3, 4, 5 and 7 are ok.

- [ ] **Step 1: Write the failing test**

```python
def test_report_never_contains_secrets(self):
    out = probe.redact({"a": "pw-123", "b": [{"c": "Bearer key-9"}]}, ["pw-123", "key-9"])
    self.assertNotIn("pw-123", json.dumps(out))
    self.assertNotIn("key-9", json.dumps(out))

def test_gate_needs_alias_credential_submit_revoke(self):
    ok = {n: True for n in ("alias", "credential", "submit", "revoke")}
    self.assertEqual(probe.gate(ok), "pass")
    for n in ok:
        self.assertEqual(probe.gate({**ok, n: False}), "fail")
```

Load the extensionless script like this (also used by Task 3 onward; registering in `sys.modules` is required for dataclasses):

```python
loader = importlib.machinery.SourceFileLoader("mail_probe", str(BIN / "murzak-mail-probe"))
spec = importlib.util.spec_from_loader("mail_probe", loader)
probe = importlib.util.module_from_spec(spec); sys.modules["mail_probe"] = probe
loader.exec_module(probe)
```

- [ ] **Step 2:** Run `python deploy/vps/test/mail_probe_test.py -v`. Expected: FAIL (script missing).
- [ ] **Step 3: Implement** `redact(obj, secrets)`, `gate(results: dict[str, bool]) -> str` and `main()` running the steps above (`urllib.request`, `smtplib`, `ssl`).
- [ ] **Step 4:** Run the test. Expected: PASS. Commit: `feat(mail): live probe for ERP sender support in Stalwart`.
- [ ] **Step 5: Ask the owner, then run on the VPS:** `python3 murzak-mail-probe > probe-report.json`
- [ ] **Step 6: Record** each working request and response (secrets redacted) as fixtures named `domain-get`, `account-get`, `alias-add`, `credential-create`, `credential-list`, `credential-delete` (`-request.json` / `-response.json`), and write the results doc. Commit.

**If `gate` is `fail`: stop and report to the owner. Do not fall back to the owner's password or a relay.**

---

### Task 2: `murzak-shop-mail` can report and set a per-site sender

**Files:**
- Modify: `deploy/vps/bin/murzak-shop-mail`
- Create: `deploy/vps/test/shop_mail_test.py`

**Interfaces (produces):**
- `murzak-shop-mail <site>...`: shared no-reply from `shop-mail.env`, as today. Exit codes unchanged.
- `murzak-shop-mail --status <site>...`: one stdout line per site, `{"site": s, "default": null}`, `{"site": s, "default": {"name": n, "emailId": e}}` (the enabled default outgoing account) or `{"site": s, "error": "..."}`. Exit 0, or 1 if any site errored. Does not read `shop-mail.env`.
- `murzak-shop-mail --sender <site>`: env `SENDER_NAME`, `SENDER_ADDRESS`, `SENDER_LOGIN`, `SENDER_SMTP_HOST`, `SENDER_SMTP_PORT` (default 465), `SENDER_SMTP_SECURITY` (`ssl` or `starttls`; default `ssl` for port 465, else `starttls`); password on the first stdin line. Does not read `shop-mail.env`. Exit 0 applied, 2 refused, 1 site or SMTP rejected. Stdout empty.
- Both writing modes: optional `SENDER_RETIRE_ACCOUNT=<name>` sets `enable_outgoing=0, default_outgoing=0` on that account after the new one saves.
- `--sender` refuses (exit 2) when an Email Account with the target name exists with a different `email_id`. The shared mode keeps updating its own account in place, so a changed `SHOP_MAIL_FROM` still rolls out.
- Commands run directly, without sudo, when `id -un` equals `BENCH_USER` (as in `murzak-shop-lifecycle`'s `as_bench`).

- [ ] **Step 1: Write the failing tests.** The harness builds a temp `BENCH_DIR` with `sites/<site>/` and a fake `env/bin/python` that appends its `SHOP_*`/`SENDER_*` env and received `SMTP_PW` to a log file and prints a canned line; it sets `BENCH_USER` to the current user.

```python
def test_status_needs_no_shared_config(self):
    r = self.run_script("--status", SITE, env={"MURZAK_SHOP_MAIL_ENV": "/nonexistent"})
    self.assertEqual(r.returncode, 0)
    self.assertEqual(json.loads(r.stdout.splitlines()[-1])["site"], SITE)

def test_sender_passes_password_on_stdin_only(self):
    r = self.run_script("--sender", SITE, env=SENDER_ENV, stdin="s3cret-pw\n")
    self.assertEqual(r.returncode, 0); self.assertEqual(r.stdout, "")
    self.assertNotIn("s3cret-pw", r.stderr)
    self.assertEqual(self.fake_log()["SMTP_PW"], "s3cret-pw")
    self.assertEqual(self.fake_log()["SHOP_MAIL_NAME"], "Acme Traders")

def test_sender_refuses_missing_field_or_password(self):
    self.assertEqual(self.run_script("--sender", SITE, env={**SENDER_ENV, "SENDER_ADDRESS": ""}, stdin="x\n").returncode, 2)
    self.assertEqual(self.run_script("--sender", SITE, env=SENDER_ENV, stdin="").returncode, 2)

def test_name_taken_by_other_address_exits_2(self):
    # fake python prints {"state": "name_taken"}
    self.assertEqual(self.run_script("--sender", SITE, env=SENDER_ENV, stdin="x\n").returncode, 2)
```

- [ ] **Step 2:** Run `python deploy/vps/test/shop_mail_test.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Parse the mode before loading `shop-mail.env`. Both writing modes feed one embedded Python block (the existing one) through the same `SHOP_*` variables; in `--sender` mode that block prints `{"state": "name_taken"}` without saving when the name belongs to another address, and retires `SHOP_RETIRE_ACCOUNT` after the save. Keep the header comment accurate.
- [ ] **Step 4:** Run tests (PASS) and `bash -n deploy/vps/bin/murzak-shop-mail`.
- [ ] **Step 5:** Commit: `feat(mail): shop-mail can report and set a per-site sender`.

---

### Task 3: Decision rules

**Files:**
- Create: `deploy/vps/bin/murzak-mail-link`, `deploy/vps/test/mail_link_test.py`

**Interfaces (produces):**
```python
@dataclass(frozen=True)
class MailOrder:
    name: str; status: str; created: str; state: str; plan_id: str; domain: str
    business_name: str; owner_local_part: str; stalwart_domain_id: str | None

def parse_orders(rows: list[dict]) -> list[MailOrder]      # rows: name, status, creation, config_json; skips rows without a usable mailSetup
def good_orders(account: dict, orders: list[MailOrder]) -> list[MailOrder]   # oldest first
def sender_name(business_name: str, domain: str) -> str
def plan_site(current: dict | None, record: dict | None, desired: MailOrder | None,
              shared_from: str | None, credential_ok: bool) -> str
```
`parse_orders` reads `config_json.mailSetup`: `state`, `planId`, `domain`, `businessName`, `stalwartDomainId`, `mailboxes[0].localPart`.

Rules:
- Good order: `state == "live"`, order `status` not `Cancelled`/`Deleted`, `account["account_status"]` not Suspended/Cancelled (case-insensitive), and no `selected_services` row with `service_id == plan_id` and `status == "Suspended"`.
- `sender_name`: drop `< > " \`, turn control characters into spaces, collapse whitespace, strip, cut to 100; empty gives the domain.
- Ours to change: `current is None`, or `current.emailId == shared_from`, or `current` matches `record` on both `accountName` and `emailId`.
- `plan_site` returns `skip_customer` if not ours; with a `desired`: `noop` when current matches record, `emailId == "accounts@" + desired.domain` and `credential_ok`, else `apply_domain`; without: `leave` if no `shared_from`, `noop` if `current.emailId == shared_from`, else `apply_shared`.

- [ ] **Step 1: Write the failing tests** (`order(**kw)` builds a live `MailOrder` for `acme.co.ke`, plan `mail-starter`):

```python
def test_good_orders_filters_every_lapse_signal(self):
    a = {"account_status": "Active", "selected_services": []}
    self.assertEqual(len(ml.good_orders(a, [order()])), 1)
    self.assertEqual(ml.good_orders(a, [order(state="provisioned")]), [])
    self.assertEqual(ml.good_orders(a, [order(status="Cancelled")]), [])
    self.assertEqual(ml.good_orders({**a, "account_status": "Suspended"}, [order()]), [])
    row = {"service_id": "mail-starter", "status": "Suspended"}
    self.assertEqual(ml.good_orders({**a, "selected_services": [row]}, [order()]), [])

def test_good_orders_oldest_first(self):
    got = ml.good_orders(ACTIVE, [order(name="B", created="2026-02-01"), order(name="A", created="2026-01-01")])
    self.assertEqual([o.name for o in got], ["A", "B"])

def test_sender_name_is_cleaned(self):
    self.assertEqual(ml.sender_name('Acme <b> "Traders"\r\nBcc: x@y', "acme.co.ke"), "Acme b Traders Bcc: x@y")
    self.assertEqual(ml.sender_name(' <> ', "acme.co.ke"), "acme.co.ke")
    self.assertEqual(len(ml.sender_name("x" * 300, "a.ke")), 100)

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
```

- [ ] **Step 2:** Run `python deploy/vps/test/mail_link_test.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the interfaces. Script starts `#!/usr/bin/env python3` and only runs `main()` under `if __name__ == "__main__"`.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(mail): decide what each ERP site should send as`.

---

### Task 4: Stalwart adapter and state file

**Requires Task 1 `gate: pass`.**

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-link`, `deploy/vps/test/mail_link_test.py`

**Interfaces (produces):**
```python
class StalwartError(Exception): ...          # message holds method name and error type only
class Stalwart:
    def __init__(self, base_url: str, auth_header: str, http: Callable[[str, dict, dict], tuple[int, dict]] | None = None)
    def domain(self, name: str) -> dict | None                      # {"id", "description"}
    def account(self, domain_id: str, local_part: str) -> dict | None   # {"id", "aliases"}; real mailbox names only
    def ensure_alias(self, account_id: str, domain_id: str, local_part: str) -> None   # keeps other aliases
    def list_credentials(self, account_id: str) -> list[dict]       # [{"id", "description"}]
    def create_credential(self, account_id: str, description: str) -> tuple[str, str]   # (id, secret)
    def delete_credential(self, account_id: str, credential_id: str) -> None            # already gone is success
class State:
    def __init__(self, path: Path, log: Callable[[str], None])
    def get(self, site: str) -> dict | None
    def put(self, site: str, record: dict) -> None
```
Record keys: `accountName, emailId, accountId, credentialId, orderName, pendingRevoke: [{accountId, credentialId}], retryAfter: float`. `get` reads the file on every call. State writes are atomic (temp file + `os.replace`) with mode 0600; an unreadable or invalid file is renamed `<name>.corrupt`, logged, and treated as empty.

All wire shapes live in one `STALWART_SHAPES` table, copied from the Task 1 fixtures.

- [ ] **Step 1: Write the failing tests.** `FakeHttp(*fixture_names)` returns the recorded responses in order and stores request bodies.

```python
def test_requests_match_recorded_shapes(self):
    # for each method: call it with the fixture's ids and assert the sent body equals <name>-request.json
    ...one test method per fixture: domain, account, ensure_alias, list/create/delete credential

def test_errors_carry_no_request_data(self):
    s = ml.Stalwart("http://x", "Bearer KEY123", http=lambda *a: (500, {}))
    with self.assertRaises(ml.StalwartError) as c: s.domain("acme.co.ke")
    self.assertNotIn("KEY123", str(c.exception)); self.assertNotIn("acme.co.ke", str(c.exception))

def test_ensure_alias_is_noop_when_present(self):
    # account already lists the alias: only the read request is sent

def test_state_round_trip_and_corrupt_file(self):
    st = ml.State(path, log); st.put("s", {"emailId": "e"})
    self.assertEqual(ml.State(path, log).get("s"), {"emailId": "e"})
    path.write_text("{not json")
    self.assertIsNone(ml.State(path, log).get("s"))
    self.assertTrue(path.with_name(path.name + ".corrupt").exists())
```

- [ ] **Step 2:** Run tests. Expected: FAIL.
- [ ] **Step 3: Implement.** Default `http` uses `urllib.request` with a 15s timeout; transport exceptions become `StalwartError`.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(mail): Stalwart adapter and link state for the host script`.

---

### Task 5: The sweep

**Files:**
- Modify: `deploy/vps/bin/murzak-mail-link`, `deploy/vps/test/mail_link_test.py`

**Interfaces:**
- Consumes: Task 2 CLI, Task 3 functions, Task 4 classes.
- Produces:
```python
class Frappe:   web_account(name) -> dict ; mail_orders(web_account) -> list[dict]        # raise ReadError
class Sites:    tenant_sites() -> list[tuple[str, str]]            # (site, web_account) from site_config.json
                status(sites: list[str]) -> dict[str, dict]        # via --status, one subprocess for all
                apply_domain(site, *, name, address, login, password, retire=None) -> None  # raises ApplyError
                apply_shared(site, *, retire=None) -> None
@dataclass
class Ctx: frappe; stalwart; sites; state; shared_from: str | None; now: Callable[[], float]; log: Callable[[str], None]
def link_site(ctx, site: str, web_account: str, status: dict) -> str
    # "noop" | "applied_domain" | "applied_shared" | "skipped_customer" | "left" | "backoff" | "failed"
def sweep(ctx) -> int                      # 1 if any site "failed", else 0; one site's error never stops the others
def main(argv: list[str]) -> int           # "sweep" | "site <name>"; 2 bad input
```
- `Sites.apply_domain` sets `SENDER_SMTP_PORT` from `MAIL_SMTP_PORT` (default 465) and lets shop-mail derive the security.
- CLI config (env overrides in brackets): `/etc/murzak/frappe-api.env` [`MURZAK_FRAPPE_ENV`]; `/etc/murzak/stalwart-admin.env` [`MURZAK_STALWART_ENV`], mode 400/600 else refuse; `/etc/murzak/shop-mail.env` [`MURZAK_SHOP_MAIL_ENV`], optional, supplies `shared_from` = `SHOP_MAIL_FROM`; state `/var/lib/murzak/mail-link.json` [`MURZAK_MAIL_LINK_STATE`]; `BENCH_DIR`, `BENCH_SITE_SUFFIX`, `MURZAK_SHOP_MAIL_BIN`.
- Mail order query: `Checkout Order`, filters `web_account = X` and `config_json like %"mailSetup"%`, fields `name, web_account, status, creation, config_json`, `limit_page_length=0`. A response without a `data` list/object is a `ReadError`.

Behaviour of `link_site`, in order:
1. Retry any `pendingRevoke` entries.
2. Read account and orders. The desired order is the first good order whose Stalwart domain is its own: `description == "murzak-order:" + name` or `id == stalwart_domain_id`. Log when more than one qualifies.
3. Good orders exist but Stalwart is not configured: `left`.
4. Target mailbox: a real mailbox named `accounts` if there is one (no alias), else the owner's mailbox.
5. `credential_ok`: `record.accountId` is the target and `record.credentialId` is in its credential list.
6. `apply_domain`: within `retryAfter` return `backoff`; ensure alias, create credential `murzak-erp:<site>`, write the site (login is the target mailbox address, retire the previous account if its name differs), save the record, delete every other `murzak-erp:<site>` credential. If the write fails, delete the new credential (queue it in `pendingRevoke` if that fails) and set `retryAfter = now + 1800`.
7. `apply_shared`: honour `retryAfter`; write the shared sender (retiring the domain account), record it, then delete the old credential or queue it. The alias stays.
8. An `error` status, or any `ReadError` or `StalwartError` before a write: `failed`, site untouched.

- [ ] **Step 1: Write the failing tests** with in-memory `FakeFrappe`, `FakeStalwart` (counts live credentials) and `FakeSites` (stores each site's default account):

```python
def test_email_and_site_both_live(self):
    self.assertEqual(self.link(), "applied_domain")
    self.assertEqual(self.sites.default[SITE]["emailId"], "accounts@acme.co.ke")
    self.assertEqual(self.sites.last_login, "jane@acme.co.ke")
    self.assertEqual(self.stalwart.aliases("jane"), ["accounts"])
    self.assertEqual(self.link(), "noop"); self.assertEqual(len(self.stalwart.creds), 1)

def test_site_first_then_email(self):
    # no orders: "applied_shared"; add a live order: "applied_domain"

def test_cancelled_order_falls_back_and_revokes(self):
    self.link(); self.frappe.orders[0]["status"] = "Cancelled"
    self.assertEqual(self.link(), "applied_shared"); self.assertEqual(self.stalwart.creds, {})
    self.assertEqual(self.sites.retired, ["Acme Traders"])

def test_existing_accounts_mailbox_gets_no_alias(self):
    # login "accounts@acme.co.ke", no alias added

def test_other_orders_domain_is_never_used(self):
    self.stalwart.domain_description = "murzak-order:SOMEONE-ELSE"; self.stalwart.domain_id = "other"
    self.assertEqual(self.link(), "applied_shared"); self.assertEqual(self.stalwart.creds, {})

def test_no_shared_config_leaves_lapsed_site_and_credential(self):
    self.link(); self.ctx.shared_from = None; self.frappe.orders[0]["status"] = "Cancelled"
    self.assertEqual(self.link(), "left"); self.assertEqual(len(self.stalwart.creds), 1)

def test_failed_write_keeps_no_credential_and_backs_off(self):
    self.sites.fail = True
    self.assertEqual(self.link(), "failed"); self.assertEqual(self.stalwart.creds, {})
    self.assertEqual(self.link(), "backoff"); self.assertEqual(self.stalwart.created, 1)
    self.clock += 1801; self.sites.fail = False; self.assertEqual(self.link(), "applied_domain")

def test_dropped_credential_is_recreated(self):
    self.link(); self.stalwart.creds.clear()
    self.assertEqual(self.link(), "applied_domain"); self.assertEqual(len(self.stalwart.creds), 1)

def test_failed_revoke_is_retried(self):
    # delete_credential raises once during fallback; next pass removes it

def test_unreadable_frappe_or_stalwart_leaves_site(self):
    # "failed", sites.default unchanged, no credentials created

def test_lost_state_never_touches_unproven_sender(self):
    self.link(); self.state_path.unlink()
    self.assertEqual(self.link(), "skipped_customer")

def test_sweep_continues_after_one_failure(self):
    # two sites, first account unreadable: second still applied, sweep returns 1

def test_password_never_logged(self):
    self.link(); self.assertNotIn(self.stalwart.last_secret, "\n".join(self.logs))
```

- [ ] **Step 2:** Run tests. Expected: FAIL.
- [ ] **Step 3: Implement.** `main` takes an exclusive non-blocking `fcntl.flock` on `<state>.lock` (skip when `fcntl` is unavailable); a held lock logs and exits 0. `Sites.apply_*` pass the password on stdin to `murzak-shop-mail`. `Sites.tenant_sites` skips sites without the owner stamp. `site <name>` validates the suffix and existence like `check_site` in `murzak-shop-lifecycle`.
- [ ] **Step 4:** Run all three test files. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(mail): sweep that links business email to ERP and POS sites`.

---

### Task 6: Wire it in and document it

**Files:**
- Modify: `deploy/vps/bin/murzak-bench-runner` (after step 0c), `deploy/vps/bin/murzak-bench-provision` (step 6d), `deploy/vps/README.md`
- Create: `docs/runbooks/business-email-erp-sender.md`
- Test: `deploy/vps/test/mail_link_test.py`

- [ ] **Step 1: Write the failing test**

```python
def test_wiring_is_non_fatal(self):
    runner = (BIN / "murzak-bench-runner").read_text(encoding="utf-8")
    self.assertIn("/usr/local/bin/murzak-mail-link sweep || log", runner)
    prov = (BIN / "murzak-bench-provision").read_text(encoding="utf-8")
    self.assertIn('/usr/local/bin/murzak-mail-link site "$SITE" >&2 || mail_rc=$?', prov)
```

- [ ] **Step 2:** Run tests. Expected: FAIL.
- [ ] **Step 3: Wire.** Runner step `0d`, guarded by `-x`, same shape as `0c`. Provision step 6d becomes (keeping the existing `case "$mail_rc"` messages, which now name the command that ran):

```bash
mail_rc=0
if [ -x /usr/local/bin/murzak-mail-link ]; then
  /usr/local/bin/murzak-mail-link site "$SITE" >&2 || mail_rc=$?
elif [ -n "$POS_HOST" ]; then
  /usr/local/bin/murzak-shop-mail "$SITE" >&2 || mail_rc=$?
fi
```

- [ ] **Step 4: Document.** README install rows for `murzak-mail-link` (0755) and the root-only `stalwart-admin.env`. Runbook: prerequisites (Task 1 pass, email dry run in `docs/runbooks/email-hosting.md` done), install, `murzak-mail-link site <site>` by hand, rollback (remove the binary; to switch a site back, `murzak-shop-mail <site>`), and a warning that the first sweep gives every existing customer site with no sender the shared no-reply one.
- [ ] **Step 5:** Run tests (PASS); `bash -n` both scripts. Commit: `feat(mail): run the email link from the bench runner and provisioner`.

---

### Task 7: Live verification

**Needs the owner:** VPS root, a yes before anything touches the live server, and the email lane's first live dry run completed.

- [ ] Install per the runbook, with the runner timer stopped.
- [ ] Throwaway account with a live mail order and a throwaway bench site: `murzak-mail-link site <site>` ends `applied_domain`; a second run ends `noop`.
- [ ] Request a password reset on the site: the mail arrives from `accounts@<domain>` with the business name, passes SPF and DKIM, and a reply lands in the owner's inbox.
- [ ] Reset the owner's mailbox password in the portal; the next run restores sending.
- [ ] Set the order `Cancelled`; the run ends `applied_shared`, mail comes from the no-reply address, and the ERP credential is gone.
- [ ] `bench drop-site` the throwaway site, delete the test records, restart the timer, watch two runner passes in the journal.
- [ ] Record results in the runbook. Commit.
