# Trial business email order

Written 2026-11-30. The steps come from the code and read-only checks. **No order has
ever been run**, so expect surprises.

## First: install the webmail publisher

Without it `webmail.<customer domain>` does not open and the order never goes live.
Follow "Customer webmail addresses" in
[deploy/vps/README.md](../../deploy/vps/README.md#customer-webmail-addresses-webmailcustomer-domain).

## Know this: payments are in test mode

The backend has `MPESA_ENV=sandbox` and `PAYPAL_ENV=sandbox`.

- The trial can be paid with a PayPal test buyer, so no money moves.
- Real customers cannot pay you yet. Switch both to live before selling.
- Until then, someone with a PayPal test account could possibly get real service
  without paying.
- I have not checked what an M-Pesa sandbox prompt does on a real phone. Use PayPal.

## 1. Pick a domain

- You own it, and **no email is in use on it** (its mail records will be replaced).
- It is not `murzaktech.tech`, `murzaktech.com` or any name under them (refused).
- No other site on the server uses it, and its DNS has no proxy in front.

## 2. Turn the go-live sweep on

1. Coolify → Patient Zero → production → `murzak-website-automated` → Environment Variables.
2. Set `MAIL_LIVE_SWEEP_MS` to `120000` (it is `0` now), save, and redeploy.

The sweep acts on every waiting mail order, so do this when yours is the only one.

## 3. Get a PayPal test buyer

At `developer.paypal.com`, open Testing tools → Sandbox accounts and note a
**Personal** account's sign-in details.

## 4. Place the order

1. Open `https://website.murzaktech.tech/email/setup` and sign in with a test customer account.
2. Fill in:
   - **Domain:** your trial domain.
   - **Plan:** Starter (KES 450 a month, 3 mailboxes of 5 GB, no setup fee in the catalogue).
   - **Mailboxes:** for example `info` and `sales` (`postmaster` is added for you).
   - **Business name:** for example `Trial Client Ltd`.
   - **Contact email:** an inbox you can read that is **not** on the trial domain.
   - **M-Pesa number:** the form asks for it.
3. On the checkout page, pay with **PayPal** using the test buyer.

## 5. Watch it build

The order page (`/mail/order/<order id>`) shows payment, domain, mail, webmail and
DNS. The job runner looks for work every 60 seconds. The webmail step restarts
webmail **for everyone** and can take more than 5 minutes.

If it stops: the job tries 3 times, then waits for you. In the admin portal open
Provisioning → Jobs, read the reason, fix it, and press **Retry**.

Within a few minutes of the DNS being in place, `sudo journalctl -u
murzak-webmail-vhost.service -n 30` shows `published https://webmail.<domain>`.

Check straight away:

- [ ] The record list has **two** `_domainkey` TXT records, one `k=rsa` and one `k=ed25519`.
- [ ] `https://test.cloud.murzaktech.tech` still shows "Test Client Mail".
- [ ] `https://webmail.cloud.murzaktech.tech` still opens.
- [ ] In Coolify, the webmail (Bulwark) service lists `webmail.cloud`, `test.cloud` and
      your `webmail.<domain>` address.

## 6. Add the DNS records

At your domain's DNS host, add what the status page shows: MX, SPF, DMARC, both
DKIM records and the `webmail` CNAME. Paste the long RSA value whole.

## 7. Prove it works

- [ ] The order turns **live** a few minutes after the records resolve.
- [ ] **One** hand-over email reaches the contact address.
- [ ] Set a first password on the status page and sign in at `https://webmail.<domain>`.
      Your business name shows.
- [ ] Send a message to Gmail, open "Show original": SPF, DKIM (rsa) and DMARC all
      **PASS**. An `ed25519` fail is expected.
- [ ] A reply from Gmail arrives.
- [ ] Reset the password from your phone: it asks for the emailed code.
- [ ] "Add to my phone": the QR code works on a real phone.
- [ ] Google Analytics DebugView shows no hit containing the status link.
- [ ] Check whether nginx logs `/api/mail/status/<token>` (that token is a 30-day key).

## 8. Clean up

1. In Stalwart admin, delete the trial mailboxes, then the trial domain.
2. In Frappe, change the order's `mailSetup.state` away from `provisioned` / `live`
   and cancel it. Otherwise the next mail order adds its webmail entry back.
3. In Coolify, remove the trial entry from the webmail service's `DOMAIN_BRANDING`
   and its address, then restart the service.
4. On the server: `sudo flock /run/murzak-webmail-vhost.lock murzak-webmail-vhost --remove webmail.<domain>`.
5. Remove the trial DNS records.
6. Set `MAIL_LIVE_SWEEP_MS` back to `0` until you are ready to sell, and redeploy.

## Still needed before selling

Live payment settings, the mail guard installed, and a passed backup restore drill.
The full list is in [email-hosting.md](email-hosting.md).
