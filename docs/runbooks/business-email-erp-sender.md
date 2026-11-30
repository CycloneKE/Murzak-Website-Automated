# Business email as the ERP/POS sender - install runbook

For the owner/operator. Written 2026-11-30.
Design: `docs/superpowers/specs/2026-11-25-business-email-erp-sender-design.md`
(its "Amendments" section replaces earlier lines).

`murzak-mail-link` runs on the server as root. For each customer ERP/POS site
(`*.erp.murzaktech.tech` with an owner stamp):

- the customer has live Business Email: the site sends as
  `accounts@<their domain>`, using its own app password on the owner's mailbox;
- otherwise: the site sends through the shared Murzak no-reply sender;
- the customer set up their own outgoing account: nothing is changed.

`murzak-bench-runner` runs it on every pass (10 minute limit).
`murzak-bench-provision` runs it for each new site (5 minute limit). At the limit
it is told to stop, and is killed if it is still running 30 seconds later.

If that run fails for a POS shop, for any reason, or `murzak-mail-link` is not
installed, the provisioner asks `murzak-shop-mail --status` and gives the shop
the shared sender only if it has no sender at all. A shop with any sender, or one
that cannot be read, is left alone. The log says which of these happened.

**Not yet verified on Linux.** The code was written and tested on Windows, where
the tests for signals, process groups and file modes are skipped. Steps 3 and 6
are that verification. If either one fails, stop there and do not go on.

> **Warning: the first pass changes live customer sites.** Every existing
> customer site that has no outgoing sender gets the shared no-reply one (if
> `/etc/murzak/shop-mail.env` is configured). Where the customer has live
> Business Email, their site gets `accounts@<their domain>` instead, whether it
> had no sender or the shared one. On a first install nothing runs automatically
> until step 9.

Commands are labelled **On your Windows PC (PowerShell)** or **On the server
(shell)**. The server login is an unprivileged user with `sudo`.

---

## 1. Prerequisites

- [ ] The live Stalwart probe passed (done 2026-11-30:
      `docs/superpowers/specs/2026-11-25-stalwart-probe-results.md`).
- [ ] The email lane's live dry run in `docs/runbooks/email-hosting.md` is done.
- [ ] `murzak-bench-runner` and its timer are installed and working
      (`deploy/vps/README.md`).
- [ ] The files below are on the server.

**On the server (shell)** - check them. This prints no secret values:

```bash
sudo ls -l /etc/murzak/frappe-api.env /etc/murzak/stalwart-admin.env /etc/murzak/shop-mail.env
sudo grep -oE '^(export )?[A-Z_]+' /etc/murzak/stalwart-admin.env
```

- `frappe-api.env` is required.
- `stalwart-admin.env` is **already on the server**. Do not overwrite it. It must
  be owned by root with mode `-rw-------` (600), and the second command must list
  `STALWART_URL`, `STALWART_API_KEY`, `STALWART_AUTH`, `MAIL_HOST` and
  `MAIL_SMTP_PORT`.
- `shop-mail.env` is the shared sender (`deploy/vps/README.md`, "Shop email").
  Without it, no site falls back to the no-reply sender.

Only if `stalwart-admin.env` is really missing, create it without replacing
anything, then type the values in the editor (never put the key in a command):

```bash
sudo test -e /etc/murzak/stalwart-admin.env || sudo install -m 0600 /dev/null /etc/murzak/stalwart-admin.env
sudo nano /etc/murzak/stalwart-admin.env
```

The lines it takes (values are read as written, so no comment after a value):

```
STALWART_URL=https://stalwart.cloud.murzaktech.tech
STALWART_API_KEY=
STALWART_AUTH=bearer
MAIL_HOST=stalwart.cloud.murzaktech.tech
MAIL_SMTP_PORT=465
```

`STALWART_AUTH=basic` also needs `STALWART_API_USER`.

## 2. Copy the files to the server

Use an up to date checkout of the branch that contains this feature.

**On your Windows PC (PowerShell)**, from the repository folder. Put your own
login and server in the first line:

```powershell
$server = "LOGIN@SERVER"
ssh $server "mkdir -p mail-link-install"
scp -r deploy/vps/bin deploy/vps/test "${server}:mail-link-install/"
```

## 3. Run the tests on the server

**On the server (shell)**, without `sudo`. The tests use temporary folders only.

```bash
cd ~/mail-link-install
python3 -B test/mail_link_test.py
python3 -B test/shop_mail_test.py
python3 -B test/mail_probe_test.py
```

Each must end with `OK` and nothing skipped: the tests Windows skips run here. A
failure, or `skipped=` in the last line, means stop and find out why.

## 4. Compare and back up what is installed

**On the server (shell)**:

```bash
cd ~/mail-link-install
diff /usr/local/bin/murzak-shop-mail bin/murzak-shop-mail
diff /usr/local/bin/murzak-bench-runner bin/murzak-bench-runner
diff /usr/local/bin/murzak-bench-provision bin/murzak-bench-provision
```

Only email changes should show. If the installed copy has anything else that the
new one lacks, stop.

```bash
sudo install -d -m 0700 /root/mail-link-rollback
sudo cp -pn /usr/local/bin/murzak-shop-mail /usr/local/bin/murzak-bench-runner /usr/local/bin/murzak-bench-provision /root/mail-link-rollback/
```

## 5. Install the two mail scripts

Nothing calls `murzak-mail-link` yet on a first install.

**On the server (shell)**:

```bash
cd ~/mail-link-install
sudo install -m 0755 bin/murzak-shop-mail /usr/local/bin/
sudo install -m 0755 bin/murzak-mail-link /usr/local/bin/
```

Check that the mail server key still signs in. This only reads the domain list and
never prints the key:

```bash
sudo python3 -B - <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("mail_link", "/usr/local/bin/murzak-mail-link")
link = importlib.util.module_from_spec(importlib.util.spec_from_loader("mail_link", loader))
sys.modules["mail_link"] = link
loader.exec_module(link)
stalwart, _ = link._mail_server()
if stalwart is None:
    sys.exit("stalwart-admin.env is missing")
print("the key signs in; domains on the mail server:", len(stalwart._list("domain_get")))
PY
```

An error ending in `http 401` or `http 403` means the key is wrong or revoked.

## 6. Prove a timed-out run is really stopped

This runs the real `murzak-mail-link` and `murzak-shop-mail`, through the real
`sudo` to the bench user, against a **fake bench** whose "python" only sleeps. No
real site is read or changed.

**On the server (shell)**, all in one terminal:

```bash
T=$(mktemp -d /tmp/murzak-slow.XXXXXX)
S=slowtest.erp.murzaktech.tech
mkdir -p "$T/bench/sites/$S" "$T/bench/env/bin" "$T/out"
echo '{"murzak_web_account": "slow-test"}' > "$T/bench/sites/$S/site_config.json"
printf '#!/bin/sh\ntouch %s/out/started\nsleep 47\ntouch %s/out/survived\n' "$T" "$T" > "$T/bench/env/bin/python"
chmod -R a+rX "$T"; chmod a+x "$T/bench/env/bin/python"; chmod 1777 "$T/out"

sudo env BENCH_DIR="$T/bench" MURZAK_MAIL_LINK_STATE="$T/state.json" timeout -k 30 10 /usr/local/bin/murzak-mail-link site "$S"; echo "exit $?"
pgrep -af 'sleep 47' || echo "nothing left running"
sleep 50; ls -A "$T/out"
```

It passes only if all of these are true:

1. after about 10 seconds the log says `stopped by SIGTERM` and then `exit 124`;
2. the next line is `nothing left running`;
3. `ls` prints `started` and nothing else (no file named `survived`).

Then clean up:

```bash
sudo rm -rf "$T"
```

If it fails, a timed-out run can leave a site half written. Run
`sudo chmod -x /usr/local/bin/murzak-mail-link` and do not continue.

## 7. See what the first pass will change

**On the server (shell)**. Read-only:

```bash
SITES=$(sudo bash -c 'cd /home/murzakerp/frappe-bench/sites && grep -l murzak_web_account *.erp.murzaktech.tech/site_config.json | cut -d/ -f1')
sudo murzak-shop-mail --status $SITES
```

`"default": null` means the site has no sender and will get one. A site showing
an address that is neither the shared one nor one this script set belongs to the
customer and will be left alone.

## 8. Try sites by hand

**On the server (shell)**. This changes the one site you name. Start with a test
site whose account has live Business Email:

```bash
sudo murzak-mail-link site SITE.erp.murzaktech.tech; echo "exit $?"
sudo murzak-shop-mail --status SITE.erp.murzaktech.tech
```

The last log line gives the result:

| Result | Meaning |
|---|---|
| `applied_domain` | now sends as `accounts@<their domain>` |
| `applied_shared` | now sends through the shared sender |
| `noop` | already correct |
| `skipped_customer` | the customer's own sender; untouched |
| `left` | no shared sender to use, or no `stalwart-admin.env` while the customer has live email (a site with no sender still gets the shared one) |
| `backoff` | a change failed recently; tried again 30 minutes after the failure |
| `failed` | see the lines above it |

Exit code 0 is done, 1 failed, 2 refused (bad input or unsafe configuration).

Then request a password reset from that site. Check that the email arrives from
`accounts@<domain>` with SPF, DKIM and DMARC passing, and that a reply reaches
the owner's inbox.

When you are ready for the warning at the top to happen, run one full pass and
read it:

```bash
sudo timeout -k 30 600 /usr/local/bin/murzak-mail-link sweep; echo "exit $?"
```

## 9. Switch it on

The new provisioner needs the `murzak-shop-mail` from step 5: with an older one
it cannot read a shop's sender, so it sets none.

**On the server (shell)**:

```bash
cd ~/mail-link-install
sudo install -m 0755 bin/murzak-bench-provision /usr/local/bin/
sudo install -m 0755 bin/murzak-bench-runner /usr/local/bin/
```

A few minutes later:

```bash
sudo journalctl -u murzak-bench-runner.service --since "10 min ago" --no-pager | grep -iE "mail.link"
```

Look for `sweep done:` and the counts.

---

## Day to day

- **A mailbox password reset deletes the ERP's app password.** The site cannot
  send as `accounts@` until the next pass notices and creates a new one.
- ERP/POS mail counts against the owner mailbox's hourly sending limit.
- `murzak-mail-link` never replaces a customer's own default sender.
- A pass cut off at its limit logs `stopped by SIGTERM`; builds carry on and a
  later pass does the rest. If instead it had to be killed (no such line), check
  with `pgrep -af murzak-shop-mail` that nothing it started is still running.
- If it logs `REFUSED:` (for example the wrong file mode on
  `stalwart-admin.env`, or a missing setting), it does nothing at all. Fix the
  file. Until then the provisioner still gives the shared sender to a POS shop
  that has none, but new ERP-only sites get none. For a site that cannot wait,
  first check that it has no sender (`sudo murzak-shop-mail --status <site>`),
  then run `sudo murzak-shop-mail <site>`.
- `/var/lib/murzak/mail-link.json` records what was written to each site. It
  holds no passwords. **Do not delete it:** without it, the domain senders this
  script set look like the customer's own and are never changed again, not even
  when their email lapses.

## Rollback

All **on the server (shell)**.

1. Stop it from running. The runner then skips it. The provisioner uses
   `murzak-shop-mail` instead, only for a POS shop that has no sender: a shop with
   a sender keeps it, and new ERP-only sites get none. A pass that is already
   running finishes first.

   ```bash
   sudo rm /usr/local/bin/murzak-mail-link
   ```

   To pause instead, `sudo chmod -x /usr/local/bin/murzak-mail-link`
   (`chmod 0755` resumes).

2. Switch a site back to the shared sender. Do this after step 1, or the next
   pass moves it again.

   ```bash
   sudo murzak-shop-mail <site>
   ```

   To also stop the `accounts@` account sending, give its account name as shown by
   `--status` before the switch:

   ```bash
   sudo env SENDER_RETIRE_ACCOUNT='ACCOUNT NAME' murzak-shop-mail <site>
   ```

3. Only if needed, put the earlier scripts back:

   ```bash
   sudo sh -c 'install -m 0755 /root/mail-link-rollback/murzak-* /usr/local/bin/'
   ```

   Always use `install` here, never `cp`: `cp` rewrites a script in place, and a
   runner or build that is under way would carry on reading the new text from the
   middle. `install` replaces the file, so what is running keeps the old one. The
   `sh -c` is needed because only root can list that folder.

   The earlier provisioner sets the shared sender on every POS shop it runs for,
   even one that already has a sender of its own.

4. The app passwords named `murzak-erp:<site>` stay on the owners' mailboxes
   until deleted in Stalwart. Keep the state file in case you install again.
