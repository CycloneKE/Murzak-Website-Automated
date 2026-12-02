# Business email sends for the customer's ERP and POS

Approved: 2026-11-25. Status: design approved, not built.

## Why

The owner's complaint: Murzak's products do not feel like one connected system. Today a
customer can buy Business Email on their own domain and Murzak ERP or POS from us, and the
two never meet. The POS sends from a shared Murzak no-reply address, and an ERP-only site
cannot send email at all. The first visible piece of "these work together" is that the
customer's own email address is what their ERP and POS send from, with no setup by the customer.

Success: a customer who owns both products sees every email their ERP/POS site sends (ERPNext
invoices and notifications; the POS's password-reset codes, staff sign-in emails and low-stock
alerts) arrive from `accounts@theirdomain`, and replies to those
emails land in the owner's normal inbox, without anyone at Murzak or the customer touching a
setting.

## Goals

- Any customer account with **both** a live Business Email order and one or more ERP/POS
  (bench) sites gets those sites sending as `accounts@<mail domain>`.
- Replies to `accounts@` are delivered to the owner's existing mailbox. It must not use one of
  the plan's mailbox slots.
- Works in either purchase order (email first, ERP first, or both in one checkout), and keeps
  working when either side is rebuilt or the mail password is rotated.
- When the email order stops being live (cancelled, lapsed, never verified), the site falls
  back to the Murzak no-reply sender so it can still send password resets.

## Non-goals

- Incoming mail into the ERP (replies threading into ERPNext documents). Possible later via
  Frappe's incoming Email Account; not in this piece.
- Any storefront or portal copy about "works together". That is the separate visibility
  project. A small portal line saying "Your ERP sends as accounts@…" is welcome but optional
  (see Left to the builder).
- More apps / the Coolify-template catalogue import. Separate project.
- Raising the per-mailbox sending limit.

## Anti-goals (would be a failure even if it technically works)

- A mail password or Stalwart key passing through the internet-facing app container or being
  stored in a Frappe doctype that container reads (Provisioning Job, Web Account, Sales Order).
- The owner's own login password being put into the ERP. Changing their password must not
  break ERP mail, and the ERP's access must be revocable on its own.
- Switching a site to the customer's domain before that domain's mail DNS (SPF/DKIM) verifies:
  the mail would go to spam, which is worse than the no-reply sender.
- One customer's site ever sending as another customer's domain.
- A failure in this step blocking or failing an ERP/POS build or the bench runner.

## Constraints and facts the builder needs

- **Bench sites are only touched from the host.** The app container deliberately holds no
  credential that can change the bench (the SSH bridge was rejected for that reason). Host
  scripts reach out to Frappe over HTTPS with a scoped key from `/etc/murzak/frappe-api.env`.
- **`murzak-bench-runner`** (systemd timer, every ~90s) already runs per-shop reconcile sweeps
  before its build work: step 0b `murzak-shop-setup sweep`, step 0c `murzak-shop-lifecycle
  sweep`. Each is a separate script, never fails the run, and can be run by hand. This feature
  follows the same pattern.
- **`murzak-shop-mail <site>`** already writes an outgoing Email Account into a site
  (idempotent, password over stdin, `save()` tests the SMTP connection). Today it only knows
  one shared sender from `/etc/murzak/shop-mail.env`, and is only called for POS sites at build
  time. ERP-only sites get nothing.
- **Shop owners are System Manager on their own site** and can read a stored Email Account
  password. That is acceptable here because the credential is for the customer's own mailbox
  and is scoped to it.
- **POS mail goes through the shop's own site.** In `techsavanna_pos` (repo
  MurzakTech/Murzak-PoS-Backend) all mail is `frappe.sendmail` from `api/password_reset.py`,
  `api/staff_signin_api.py` and `api/alerts.py`; per-shop POS hosts pin `/api` to that shop's
  own bench site, so the site's default outgoing Email Account is what they use. The POS does
  not email sales receipts today; adding that is out of scope. The shared `api.pos` site (Gmail)
  is untouched by this work.
- **Mail orders**: Checkout Order (`ORDER_DOCTYPE` in `mailSetupStore.js`) `config_json.mailSetup`
  holds `domain`, `businessName`, `mailboxes` (entries with a `localPart`; the first is treated
  as the owner's), and `state` (`awaiting_payment|paid|provisioned|live|needs_attention`).
  `live` is set by `mailLiveSweep` only after the domain's DNS records verify. Nothing ever
  moves a setup out of `live`: cancellation shows as Checkout Order `status = Cancelled`, and an
  unpaid renewal as Web Account `account_status` Suspended/Cancelled or a Suspended service row
  (the signals `murzak-shop-lifecycle` follows; `renewalService.js` sets them after the grace
  window). The Stalwart mailbox itself is not suspended on lapse. The order carries `web_account`,
  which is how it is matched to bench sites (Provisioning Jobs carry `web_account` too).
- **Stalwart** runs on the same VPS. The Node client (`backend/services/email/stalwartClient.js`)
  talks JMAP management at `{STALWART_URL}/jmap`. Its wire shapes are **unverified live**: the
  email lane has never run for a real customer. It supports creating accounts, setting a
  password and an outbound limit; it has no alias or app-password support yet. Mailbox
  passwords are generated, shown once, and never stored.
- **Sending limit**: `MAIL_OUTBOUND_PER_HOUR` (default 100) per mailbox. `accounts@` sends
  under the owner's mailbox, so ERP/POS mail shares that owner's limit.
- SMTP for customers is `MAIL_HOST` (`stalwart.cloud.murzaktech.tech`), submission port 587
  STARTTLS.

## Approaches considered

- **A. Host script does all of it (chosen).** A new host-side sweep, run from
  `murzak-bench-runner`, finds accounts with both products, creates the `accounts@` address and
  an ERP-only credential in Stalwart directly, and writes the site's Email Account. Keeps every
  secret on the host; matches the existing "host reaches out, container never reaches in" rule
  and the 0b/0c sweep pattern. Cost: Stalwart calls are written a second time outside the
  tested Node client, host scripts get fewer automated tests, and they are deployed by hand.
- **B. The app container does it.** Reuses the tested Node Stalwart client, but every bench
  site would need a stored login the container can use to write its Email Account: a key to
  every customer's ERP in the internet-facing container. Rejected for the same reason as the
  SSH bridge.
- **C. Stalwart trusts the bench host's IP as a relay (no password).** Rejected: every shop
  runs on that host, so any shop owner could send as any other customer's domain.

The owner picked A.

## Decided

- Sender address: `accounts@<mail domain>`, display name = `mailSetup.businessName`.
- It is an **extra address on the owner's mailbox** (the first mailbox in `mailSetup.mailboxes`),
  so replies arrive in the owner's inbox and no plan slot is used.
- Authentication: a **separate credential for the ERP** on the owner's mailbox (a Stalwart app
  password, or the nearest equivalent the live server offers), never the owner's login password.
- Trigger: a periodic, idempotent reconcile (desired state vs actual), not a one-off event at
  purchase time. This is what makes purchase order, rebuilds and cancellations all work.
- Fallback: no live mail order → the site uses the Murzak no-reply sender from
  `shop-mail.env` (today's POS behaviour, extended to ERP-only sites). If `shop-mail.env` is
  absent, leave the site's Email Account alone.

## How it works (design)

1. **New host script `murzak-mail-link`** (in `deploy/vps/bin/`), with `sweep` and `<site>`
   modes like its siblings. Runner gets step **0d** calling `murzak-mail-link sweep`, non-fatal.
2. **Find pairs.** Over the Frappe API: all active bench sites with their `web_account`; all
   Sales Orders with a `mailSetup` for those accounts. Desired sender per site:
   - the account has a mail order **in good standing** (`mailSetup.state == "live"`, order
     `status != Cancelled`, Web Account not Suspended/Cancelled, email service row not
     Suspended) → `accounts@<that domain>`;
   - otherwise → Murzak no-reply.
   Fallback therefore happens when renewal suspension does (after the grace window), not before.
   **Only Murzak-managed Email Accounts are touched.** The sweep owns one Email Account per
   site, identified by a fixed name (e.g. "Murzak mail") and recorded in the state file. If the
   site's default outgoing account is one the customer made themselves (their own Gmail,
   Office 365...), the sweep leaves the site alone and logs it, for both `accounts@` and the
   no-reply fallback.
3. **Ensure the Stalwart side** (only when desired is the customer domain), using a Stalwart
   management key in a new root-only file `/etc/murzak/stalwart-admin.env`:
   - `accounts@<domain>` is an address of the owner's mailbox. If the customer already has a
     real mailbox named `accounts`, use that mailbox instead and add no extra address.
   - An ERP credential named for the site exists on that mailbox. The plaintext is generated
     on the host, used once to write the Email Account, never logged or stored elsewhere.
     If the Email Account already holds a working credential, do not rotate it each sweep.
4. **Ensure the Frappe side** by extending `murzak-shop-mail` to accept a per-site sender
   (address, display name, SMTP login, password on stdin) instead of only `shop-mail.env`.
   `save()` already opens a real SMTP connection, so a bad credential fails loudly.
5. **Record what was applied** on the host only (a small root-only state file, e.g.
   `/var/lib/murzak/mail-link.json`: site → sender, credential id, last applied), so the sweep
   can tell "already done" without re-reading secrets, and can revoke the right credential on
   fallback.
6. **Fallback / revoke.** When a site's desired sender changes from customer domain to no-reply
   (order not live any more, site dropped, mailbox gone): write the no-reply Email Account,
   then delete the ERP credential from Stalwart. Removing the `accounts@` address is left to
   the builder (see below).
7. **Build-time.** `murzak-bench-provision` step 6d keeps calling the mail setup for new sites,
   but for **all** bench sites (ERP too, not only POS), and it should apply the same decision
   as the sweep (call `murzak-mail-link <site>`), so a customer who already has live email gets
   `accounts@` from the first minute.

## Verification

- Script-level tests in the style of the existing host-script tests, with Frappe and Stalwart
  faked, covering: email first, ERP first, both live, order goes non-live (fallback + revoke),
  existing `accounts` mailbox, two live orders on one account, `shop-mail.env` missing,
  Stalwart unreachable (site untouched, sweep continues).
- **Live verification depends on the email lane's first live dry run**
  (`docs/runbooks/email-hosting.md`). Before shipping, confirm on the real Stalwart: the JMAP
  shape for adding an address to an account, creating/deleting an app-password-style credential,
  and that SMTP submission as the extra address with that credential is accepted. Then run
  end to end on a throwaway account and site (bench `drop-site` after), sending a real
  password-reset email and replying to it.

## Left to the builder (marked as my calls, not the owner's)

- Exact Stalwart JMAP calls for the extra address and the app credential; if the live server
  has no separate credentials, stop and come back to the owner rather than falling back to the
  owner's password (that would break an anti-goal).
- Whether to remove `accounts@` on fallback or leave it (harmless either way); and whether to
  stop the customer later creating a real `accounts` mailbox that collides with the address.
- Account with two or more live mail orders: pick the oldest live one and log it. My call.
- Owner mailbox = first entry in `mailSetup.mailboxes`. My call.
- "In good standing" uses the same suspension signals and grace window as
  `murzak-shop-lifecycle`. My call.
- A customer's own default outgoing Email Account always wins; the sweep never replaces it.
  My call.
- Business Email customers on the legacy Hostinger lane (no `mailSetup`) are out of scope and
  keep the no-reply sender. My call.
- An optional one-line note in the portal (ERP/POS service page): "Sends email as
  accounts@yourdomain".
- Logging/alerting shape, consistent with the 0b/0c sweeps.

## Amendments made while planning (2026-11-25)

These replace the matching lines above.

- The Email Account cannot have a fixed name: Frappe shows the account name as the sender, and
  the sender must be the business name. Murzak-managed accounts are recognised by the state file
  and the shared sender address.
- Sites are found by the `murzak_web_account` stamp in each site's `site_config.json` (as
  `murzak-shop-lifecycle` does) instead of a Provisioning Job query.
- Stalwart's published docs describe app passwords as server-generated and do not say an admin
  can create one for another account. The first build step is a live check; if it fails, work
  stops and returns to the owner.
- The `accounts@` alias is kept on fallback. The optional portal line is out of scope.
- SMTP is not fixed at port 587: `docs/runbooks/email-hosting.md` records 587 timing out and 465
  (implicit TLS) answering. The port is configurable, default 465.

## Amendments from the final branch review (2026-12-01)

These also replace the matching lines above.

- The account being replaced (`SENDER_RETIRE_ACCOUNT`) is switched off and un-defaulted just
  before the new account saves, in the same uncommitted change: Frappe re-saves every other
  default outgoing account (testing its SMTP login), and a dead password on the old one must not
  fail the switch. No other account is touched this way. To be confirmed live (runbook).
- Before a domain write, the state record gets an `attempt` (account name, address, mailbox id,
  app password id; never the password). A later pass that finds that name and address on the site
  records it as this script's, so an unproven or late write still falls back when the email lapses.
- A state file that cannot be read is an error for that site only; only invalid content is set
  aside, as `mail-link.json.corrupt.<epoch>`, never over an earlier copy.
- The runner calls `murzak-mail-link sweep` after its builds, from an exit handler, so it runs on
  every pass without delaying a build.
- `stalwart-admin.env` must be owned by root as well as mode 600/400.
- Addresses are compared without case; account names exactly.
- No code routes around the mail guard pausing a mailbox: a paused owner mailbox means the site
  cannot send until a person unpauses it (runbook).

