# Monzo Bank Plugin for Indigo Domotics

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Plugin Version](https://img.shields.io/badge/version-2.10.2-blue.svg)](https://github.com/durosity/Indigo-Monzo-Bank/releases)

Surface your Monzo current, joint, business, Flex, Rewards and pot balances as native Indigo devices, with optional real-time transaction events, transaction-matching triggers, and automatic attachment of receipts/invoices to Monzo transactions.

This plugin uses the [Monzo Developer API](https://docs.monzo.com/). It reads balances and transactions and can attach files (receipts, invoices) to transactions — it cannot move money, make payments or touch cards. It's intended for **personal use on your own Monzo account(s)**: Monzo's terms forbid using the Developer API to access third parties' accounts.

---

## Features

- **Balance display** for every account and pot, shown as £X.XX in Indigo's State column, with an optional plugin-wide toggle to hide balances
- **Personal and business accounts** — current, joint, Flex, Rewards and Monzo Business accounts all supported under one login
- **Auto-create devices** — one button creates Indigo devices for every account and pot, with custom name templates
- **Real-time webhooks** (optional) — Monzo pushes each transaction to Indigo within seconds
- **Transaction logging** — optional per-account/pot Event Log lines like `£5.10 spent at Sainsbury's` (requires webhooks)
- **Transaction Matches trigger** — fire an Indigo trigger when a new transaction matches an amount and/or name (requires webhooks)
- **Attach PDF From Folder** action — find a matching invoice in a folder and attach it to the transaction, with duplicate-upload protection
- **Attach File To Matching Transaction** action — search a date range for a transaction and attach file(s) to it
- **Estimated APR field** on Account devices — rough "balance + 12 months interest" figure, mainly for Flex
- **Test Connection**, **Refresh All Data** and **Clean Up Webhooks** menu items
- **Numeric balance states** (`balance`, `totalBalance`, `spendToday`, `balanceWithEstApr`) for use in triggers

---

## Requirements

- **Indigo 2025.1 or later** (Python 3 plugin host)
- A free **Monzo developer account** at [developers.monzo.com](https://developers.monzo.com)
- Python 3 for the included `oauth_helper_v2.py` script (present on macOS by default)
- **For webhooks only:** a way for Monzo's servers to reach your Mac — a tunnel such as Cloudflare Tunnel or Tailscale Funnel is recommended (see below)

---

## Setup

### 1. Create an OAuth client in the Monzo developer portal

1. Go to [developers.monzo.com](https://developers.monzo.com) and sign in.
2. Click **+ New OAuth Client** and fill in:
   - **Name**: anything (e.g. "Indigo Home Automation")
   - **Redirect URLs**: `http://localhost:8080/callback`
   - **Confidentiality**: **Confidential** ← important, otherwise Monzo issues no refresh token
3. Note the **Client ID** and **Client Secret**.

### 2. Get your initial OAuth tokens

1. Download `oauth_helper_v2.py` from this repo and run it:
   ```bash
   python3 oauth_helper_v2.py
   ```
   Run it with `python3` as shown — don't execute the file directly.
2. Enter your Client ID and Client Secret when asked.
3. Copy the authorisation URL it prints into a browser that's logged in to Monzo, and approve.
4. The script prints your **Access Token** and **Refresh Token**.

> **Port 8080 already in use?** (e.g. by Docker/OrbStack) Edit the `PORT` and `REDIRECT_URI` lines near the top of the script to another port such as 8090, and change the Redirect URL on your Monzo OAuth client to match exactly.

### 3. Tap "Approve" in the Monzo app

Monzo sends an approval request to your phone. **You must tap Approve**, otherwise every API call returns 403.

### 4. Install the plugin

Download the latest `.zip` from [Releases](https://github.com/durosity/Indigo-Monzo-Bank/releases), unzip, and double-click `MonzoBank.indigoPlugin`.

### 5. Create an Auth device

1. **New Device → Monzo Bank → Monzo Authentication**
2. Paste in Client ID, Client Secret, Access Token and Refresh Token.
3. Click **Test Connection** — the Event Log should show `✓ Connection OK`.
4. Save.

### 6. Auto-create your account and pot devices

Open the Auth device and click **Auto-Create Accounts AND All Pots**. One device is created per account and per active pot. Existing devices are skipped, so it's safe to run again later.

---

## Webhooks (real-time transactions)

Without webhooks the plugin polls Monzo for balances on a timer, which is all you need for balance display. **Transaction logging, the Transaction Matches trigger and automatic invoice attachment all need webhooks**: Monzo's API only lets polling see older, historical transactions — it never sees new ones once a few minutes have passed since you authorised — so new transactions can only reach Indigo by Monzo pushing them.

### Setting up a public URL

Monzo has to be able to reach the plugin's small built-in web server (port 8765 by default). The recommended way is a **tunnel**:

- **Cloudflare Tunnel** — add a public hostname (e.g. `monzo-webhook.yourdomain.com`) pointing at `http://localhost:8765`. If `cloudflared` runs in Docker, point it at `http://host.docker.internal:8765` instead. **Do not** put this hostname behind Cloudflare Access — Monzo can't log in.
- **Tailscale Funnel** — expose port 8765 and use the `*.ts.net` URL Tailscale gives you.

Direct router port forwarding can work, but has proven unreliable (Monzo may deliver over IPv6, which port forwarding doesn't cover) and exposes your home IP.

### Turning webhooks on

1. **Plugins → Monzo Bank → Configure**
2. Tick **Use Webhooks**.
3. Enter your tunnel's base URL in **Public Webhook URL** (e.g. `https://monzo-webhook.yourdomain.com` — no path, no trailing slash).
4. Leave **Webhook Port** at 8765 unless you changed it in your tunnel.
5. Save. You should see one `✓ Webhook registered` line per account.

The plugin automatically adds a random secret path (`/whk-…/`) to your URL, shown in the read-only **Full webhook URL** field. Requests to any other path get a plain 404, so anyone stumbling on your hostname can't do anything with it.

To test: make a small transaction (e.g. move 1p into a pot) and look for `Webhook received` in the Event Log within a few seconds (debug logging on), or a transaction log line if you've enabled logging on that account.

### Keeping webhook registrations tidy

The plugin keeps exactly one webhook per account registered with Monzo. If the URL changes or the plugin restarts, it removes its own previous registration first.

When it registers, it also **automatically removes stale webhooks left behind by older versions** of this plugin — any webhook on the account carrying this plugin's `/whk-` path that isn't the current one. Webhooks belonging to other apps are never touched by this automatic cleanup.

#### Clean Up Webhooks… (menu item)

**Plugins → Monzo Bank → Clean Up Webhooks…** does a thorough cleanup: for each Monzo account it removes **every** webhook Monzo has registered except the plugin's current one, including very old registrations from before the secret path existed.

Use it if you've upgraded from an older version and webhook delivery seems unreliable, or if transactions you'd expect never show up. Progress and a summary appear in the Event Log.

> ⚠️ This also removes webhooks created by any **other** app connected to the same Monzo accounts. If you use other Monzo integrations, they'll need to re-register afterwards. If webhooks are switched off in the plugin, it removes all of them.

---

## Transaction logging

On any Account or Pot device, tick **Log transactions to Event Log**. Each new transaction then writes a line such as:

- `£5.10 spent at Sainsbury's (Monzo - Current Account)`
- `£12.99 refund from Amazon (Monzo - Current Account)`
- `£20.00 moved from Monzo - Current Account to Holiday Savings`

Requires webhooks.

---

## Transaction Matches trigger

**New Trigger → Type: Monzo Bank Event → Event: Transaction Matches…**

- **Account** — the account to watch
- **Amount** (optional) — exact amount, e.g. `943.50`. Can be a variable reference like `%%v:12345%%` so it tracks a value something else keeps updated.
- **Name Contains** (optional) — case-insensitive text matched against the merchant name or description

At least one of Amount / Name Contains must be set. The matched transaction is passed to the trigger's actions as event data: Attach PDF From Folder picks it up automatically, and other actions can use `%%e:"transactionId"%%`, `%%e:"amount"%%` and `%%e:"description"%%`. Requires webhooks.

---

## Attaching invoices and receipts

### Attach PDF From Folder

Designed to go straight after a **Transaction Matches** trigger, in that trigger's own actions.

- **Transaction ID / Amount** — leave blank to use the transaction that fired the trigger. Usually nothing to change.
- **Folder Path** — folder containing your invoices.
- **Delete file after upload** — deletes the file after a successful upload. **Off by default**; duplicate uploads are prevented either way.

It looks for a file whose name ends with ` - <amount>` before the extension, e.g. `AA Invoice 26-11-2026 - 4663791 - 943.50.pdf` matches £943.50. If several unattached files match the same amount, the **newest** (by modification time) is used. PDF, PNG and JPG are supported.

**Example — weekly invoice:** a Transaction Matches trigger on your business account with Amount set to a variable holding this week's invoice total and Name Contains set to the payer's name, followed by Attach PDF From Folder pointed at your invoices folder. When the payment lands, the matching invoice is attached automatically.

### Attach File To Matching Transaction

A standalone action for attaching files to a transaction you search for:

- **Search From / To Date** (`YYYY-MM-DD`), **Amount To Match**, optional **Name Contains**
- **File Path(s)** — one per line or comma-separated

If more than one transaction matches, nothing is attached (an ambiguous match is treated as no match). Note that searching only finds transactions Monzo's API still lets polling see (see the Webhooks section), so it's best for older transactions; for new ones, use the trigger above.

### Duplicate-upload protection

Every file attached is recorded by a fingerprint of its contents (SHA-256), so the same file is **never uploaded twice** — even if it's left in the folder, renamed or copied. Skipped files are logged as `already attached on … – skipping`. The record survives restarts and keeps the most recent 1,000 attachments.

---

## Other features

### Estimated APR (Flex/credit)
Set "Estimated APR (%)" on an Account device and the plugin exposes `balance × (1 + APR/100)` as `balanceWithEstApr`. It's a rough sanity check, not what the Monzo app shows for Flex. A per-device toggle chooses whether the State column shows the raw or APR-adjusted figure.

### Refreshing data
- **Automatic** polling on the interval in plugin preferences (default 60 minutes).
- **Manual**: Plugins → Monzo Bank → **Refresh All Data**.

### Re-authenticating
Tokens refresh automatically. If you ever get auth-required errors, re-run `oauth_helper_v2.py`, paste the new tokens into the Auth device, save, and tap Approve in the Monzo app if prompted.

---

## Troubleshooting

**"Cannot refresh token - missing on auth device: refreshToken"** — your OAuth client isn't set to Confidential. Change it in the developer portal and re-run the OAuth helper.

**"Monzo returned 403"** — tap Approve in the Monzo app.

**Transactions never appear / trigger never fires** — check webhooks are on and `Webhook received` shows in the debug log when you make a test transaction. If you upgraded from an older version, run **Clean Up Webhooks…**. Check the tunnel with `curl https://your-webhook-host/` — a `404` means the tunnel reaches the plugin (expected); a `502` means nothing is listening on the plugin's port (webhooks off, or plugin not running).

**"Transient connectivity issue talking to Monzo"** — a network blip; recovers on the next cycle.

**`permission denied` running the OAuth helper** — run it as `python3 oauth_helper_v2.py`, not directly.

---

## Known limitations

- **No payments or transfers** — the API used is read-only apart from attaching files.
- **Personal use only**, per Monzo's Developer API terms.
- **Polling can't see new transactions** — anything transaction-level needs webhooks.
- **No Flex with-interest balance** — Monzo's API doesn't expose it; the APR field is an estimate.
- **OAuth tokens are stored in the Auth device's props** — protect access to your Indigo database accordingly.

---

## License

MIT — see `LICENSE`.

## Author

[durosity](https://github.com/durosity)

## Disclaimer

Not affiliated with, endorsed by, or supported by Monzo Bank Ltd. "Monzo" is a trademark of Monzo Bank Ltd. Use at your own risk; the author accepts no responsibility for issues arising from use of this plugin, compromised tokens, or automation decisions based on API data.
