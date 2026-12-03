# Customer lifecycle emails

Two automatic emails that help us understand customers and improve the product.
Both are **off until you switch them on**, because they email real people.

| Email | Who gets it | When | What it asks |
|---|---|---|---|
| **Getting-started nudge** | A person who registered, **verified their email**, and has never ordered, tried a trial or built anything | 3 days after registering (and no later than 14 days) | "What were you hoping to find?" and offers to recommend a setup |
| **Product check-in** | The owner of a live **Murzak POS** shop | 7 days after the shop was built (and no later than 30 days) | A 1 to 5 rating in one tap, plus: what do you use most, what slows you down, what is missing |

## The promises the code keeps

- **Once only.** Each person gets each email at most once. A record is kept in Frappe (the "Lifecycle Email" doctype). The database itself refuses a second record, so two servers running at once still send one email.
- **Nothing is sent that cannot be recorded.** If the doctype is missing, nothing goes out.
- **Easy opt-out.** Every email has an unsubscribe link and the standard unsubscribe button mail apps show. A person who opts out is never emailed these again. They still get order, invoice and security emails.
- **Staff are never emailed.** Anyone in `ADMIN_EMAILS` is skipped.
- **Verified addresses only** for the nudge, so we do not mail typos or strangers.
- **Link scanners cannot unsubscribe or rate for someone.** The links open a confirm page; the action happens only when the person presses the button.
- **No more than 10 emails per run**, so a first run cannot flood anyone.
- **No password, price or promise** appears in either email.

## Turning it on (do it in this order)

1. **Install the ledger doctype in Frappe.** Run `backend/scripts/install-missing-doctypes.js` the same way you installed the others (see `docs/production-env-setup.md`). It adds "Lifecycle Email" and is safe to run again.
2. **Check these are already set** in Coolify's Environment Variables panel: `SMTP_HOST`, `SMTP_USER`, `SMTP_PASS`, `APP_BASE_URL`, `SESSION_SECRET`, `SUPPORT_EMAIL`. The sweeps refuse to run if `APP_BASE_URL`, the secret or SMTP is missing.
3. **Dry run first.** Add these and redeploy:
   ```
   LIFECYCLE_NUDGE_SWEEP_ENABLED=true
   LIFECYCLE_CHECKIN_SWEEP_ENABLED=true
   LIFECYCLE_DRY_RUN=true
   ```
   Open the container logs and look for lines like `[lifecycle-nudge] DRY RUN would email: nudge WA-0042`. Nothing is sent or recorded in a dry run. Confirm the list looks like the people you expect.
4. **Go live.** Remove `LIFECYCLE_DRY_RUN` (or set it to `false`) and redeploy. You can switch on only one of the two emails by leaving the other flag unset.
5. **Check the first real email yourself.** When the first nudge or check-in goes out, look at it in the dry-run list beforehand and, if one of the recipients is an address you own, open the email and press the unsubscribe link. Confirm the confirm page appears, press the button, and check a record with Kind `optout` appears in the Frappe "Lifecycle Email" list. The shortest delay you can set is 1 day (`LIFECYCLE_NUDGE_AFTER_DAYS=1`), so a throw-away account registered and verified yesterday is the quickest way to test the whole path.

Settings (all optional): `LIFECYCLE_NUDGE_AFTER_DAYS` (3), `LIFECYCLE_NUDGE_MAX_DAYS` (14), `LIFECYCLE_CHECKIN_AFTER_DAYS` (7), `LIFECYCLE_CHECKIN_MAX_DAYS` (30), `LIFECYCLE_SWEEP_INTERVAL_MS` (hourly, minimum 10 minutes), `LIFECYCLE_LINK_SECRET` (defaults to `SESSION_SECRET`).

## Reading what customers tell us

- **Replies** go to `SUPPORT_EMAIL`. Read them; they are the richest source.
- **Ratings and comments:** while signed in as staff, open `/api/admin/lifecycle/feedback`. It shows how many emails were sent, how many people rated, the average, a count per star, and the 25 most recent comments with the shop name. (There is no dashboard page for it yet.)
- **Raw records:** in Frappe Desk, open the "Lifecycle Email" list. Filter by Kind (`nudge`, `checkin`, `optout`) and State.

Treat comments as customer data: use them to decide what to fix, do not quote a named customer in marketing without asking them.

## Things to know

- The nudge only reaches accounts with **Email Verified** ticked. Accounts created before that field existed are unverified unless the person clicked a link, so they are left alone.
- "Never ordered" means no Checkout Order, no Provisioning Job and no Test Plan Invoice for that account. A person who only has an unpaid subscription invoice but no order still counts as never ordered.
- If an email fails to send, it is retried on later runs, up to 3 attempts, then left alone. The error is stored on the record.
- Unsubscribe links are signed with the server secret, so they cannot be guessed. Changing `SESSION_SECRET` makes links in emails already sent stop working; people can still reply to be removed.
- Marketing consent: the Kenya Data Protection Act expects an easy way to opt out and honest sender details. Both are built in. Have your own adviser confirm the wording for your needs; this is not legal advice.

## Where the code is

`backend/services/lifecycle/lifecycleEmail.js` (rules, emails, sweeps), `backend/routes/lifecycleRoutes.js` (unsubscribe, feedback, staff summary), `backend/data/doctype-lifecycle-email.json` (the ledger), `backend/test/lifecycleEmail.test.js` (99 checks).
