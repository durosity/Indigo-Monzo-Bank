#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Monzo Bank Plugin for Indigo Domotics v2.10.2
Connects to Monzo Bank API using webhooks for real-time updates
Falls back to polling if webhooks unavailable
"""

import indigo
import requests
import json
import re
import os
import hashlib
import threading
import time
import secrets
from collections import deque
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
import socket

################################################################################
class WebhookHandler(BaseHTTPRequestHandler):
    """Handle incoming webhook requests from Monzo"""
    
    plugin_instance = None
    
    def log_message(self, format, *args):
        """Suppress default HTTP logging"""
        pass
        
    def do_POST(self):
        """Handle POST requests from Monzo webhooks"""
        # Path-based authentication: only accept POSTs to the configured
        # secret path. The whole point of the path secret is that random
        # scanners hitting / get nothing actionable.
        try:
            expected_path = ""
            if self.plugin_instance:
                expected_path = self.plugin_instance._expectedWebhookPath()
            
            # urlparse-style: ignore query string for the comparison
            request_path = self.path.split("?")[0] if self.path else ""
            
            if expected_path and request_path != expected_path:
                if self.plugin_instance:
                    self.plugin_instance.debugLog(
                        f"Rejected webhook POST to wrong path: {request_path!r} (expected {expected_path!r})")
                # Generic 404 - don't leak whether the path is "close to right"
                self.send_response(404)
                self.send_header('Content-type', 'text/plain')
                self.end_headers()
                self.wfile.write(b"Not Found")
                return
        except Exception:
            # If anything in the path check goes sideways, fall through to the
            # original handler logic - we'd rather process a webhook than miss one.
            pass
        
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            
            webhook_data = json.loads(post_data.decode('utf-8'))
            
            if self.plugin_instance:
                self.plugin_instance.debugLog(f"Webhook received: {webhook_data.get('type', 'unknown')}")
                self.plugin_instance.handleWebhook(webhook_data)
            
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok"}).encode())
            
        except Exception as e:
            if self.plugin_instance:
                self.plugin_instance.errorLog(f"Error handling webhook: {str(e)}")
            self.send_response(500)
            self.end_headers()
            
    def do_GET(self):
        """Handle GET requests. The friendly status page is only served from
        the secret path; other paths return a generic 404 to avoid disclosing
        what runs here."""
        try:
            expected_path = ""
            if self.plugin_instance:
                expected_path = self.plugin_instance._expectedWebhookPath()
            request_path = self.path.split("?")[0] if self.path else ""
            
            if expected_path and request_path != expected_path:
                self.send_response(404)
                self.send_header('Content-type', 'text/plain')
                self.end_headers()
                self.wfile.write(b"Not Found")
                return
        except Exception:
            pass
        
        self.send_response(200)
        self.send_header('Content-type', 'text/html')
        self.end_headers()
        html = b"""<html><body>
        <h1>Monzo Bank Plugin Webhook Endpoint</h1>
        <p>This endpoint is active and ready to receive webhooks from Monzo.</p>
        <p>Status: <span style='color:green'>Online</span></p>
        </body></html>"""
        self.wfile.write(html)

################################################################################
class Plugin(indigo.PluginBase):
    ########################################
    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super(Plugin, self).__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)
        self.debug = pluginPrefs.get("showDebugInfo", False)
        self.showBalanceInState = pluginPrefs.get("showBalanceInState", True)
        # Webhooks were fully disabled in v2.4.9 after two compounding problems:
        # direct port-forwarding couldn't reliably deliver Monzo's webhook POSTs
        # (an IPv6 routing mismatch), and registerWebhook() used a possibly-stale
        # access token without refreshing first, so an expired token at startup
        # caused a burst of failed registrations that tripped Monzo's Cloudflare
        # rate limiter. The second issue is fixed (registerWebhook() now calls
        # getValidAccessToken() first). The first is addressed as of v2.9.0 by
        # recommending a tunnel (Cloudflare Tunnel / Tailscale Funnel) instead of
        # direct port-forwarding - sidesteps the IPv6 firewall issue entirely,
        # since the outbound-only tunnel connection doesn't care which IP
        # version Monzo's servers prefer. Default stays OFF: most installs won't
        # have a tunnel set up, and polling works fine for balance display.
        self.useWebhooks = pluginPrefs.get("useWebhooks", False)
        self.webhookPort = int(pluginPrefs.get("webhookPort", 8765))
        self.webhookUrl = pluginPrefs.get("webhookUrl", "")
        # Enforces a minimum gap between webhook registration attempts across
        # devices at startup - see deviceStartComm.
        self._webhook_reg_stagger_lock = threading.Lock()
        self._last_webhook_reg_time = 0.0
        # Path-based shared secret for the webhook endpoint. Generated once on
        # first run, persisted across restarts. Used so that the webhook URL
        # registered with Monzo is something like
        #     http://<host>:<port>/whk-<24-char-random>/
        # and the local HTTP handler rejects POSTs to any other path with 404,
        # protecting the endpoint from random scanners on the open internet.
        self.webhookPathSecret = pluginPrefs.get("webhookPathSecret", "")
        if not self.webhookPathSecret:
            # token_urlsafe(18) gives ~24 URL-safe chars (alphanum + - and _).
            # That's ~144 bits of entropy, plenty.
            self.webhookPathSecret = secrets.token_urlsafe(18)
            # Persist back to plugin prefs so it survives restarts. self.pluginPrefs
            # is what Indigo writes back to disk on shutdown, but we also write it
            # straight away in case the user disables/reinstalls before clean shutdown.
            self.pluginPrefs["webhookPathSecret"] = self.webhookPathSecret
        self.updateFrequency = float(pluginPrefs.get("updateFrequency", 60))  # 60 min fallback
        self.device_dict = {}
        self.webhook_server = None
        self.webhook_thread = None
        self.registered_webhooks = {}  # account_id -> webhook_id
        self.last_token_error_time = 0  # Track when we last showed token error
        self.token_error_interval = 21600  # Only show token error once per 6 hours
        # Per-Auth-device locks for refreshAccessToken() to serialise concurrent
        # refresh attempts. Without this, multiple Account/Pot polling threads
        # waking simultaneously would all POST the same single-use refresh token
        # to Monzo - the first wins, the rest get error responses, and the
        # winner's saved refreshToken can be race-overwritten with garbage.
        self._refresh_locks = {}  # auth_device_id -> threading.Lock
        self._refresh_locks_guard = threading.Lock()  # Protects creation of the per-device locks
        # Per-account record of recently-seen transaction IDs. Each entry is a
        # deque of the last ~50 IDs. Used to deduplicate between the polling
        # and webhook paths, and to support the "first poll silently catches
        # up" behaviour. account_id -> collections.deque
        self._seen_tx_ids = {}
        self._seen_tx_lock = threading.Lock()
        # Rate limiter for transient Monzo API errors (401 mid-flight, network
        # blips, 5xx). Without this, a 30-second outage produces one error
        # per device per polling cycle. We log once per 10 minutes.
        self._last_transient_error_time = 0
        self._transient_error_interval = 600  # 10 minutes
        # Ledger of files already attached to Monzo transactions, keyed by
        # the file's SHA-256 content hash (so a renamed or copied file is
        # still recognised). Persisted in pluginPrefs as JSON so it
        # survives restarts. Guards against the same file being uploaded
        # twice now that files are no longer deleted after upload by default.
        self._attach_ledger_lock = threading.Lock()
        
    ########################################
    def _fullWebhookUrl(self):
        """Build the full webhook URL with the path secret. Returns empty
        string if the user hasn't set webhookUrl yet. Always normalises
        trailing slashes so re-registration is idempotent."""
        base = (self.webhookUrl or "").rstrip("/")
        if not base:
            return ""
        # Path component looks like /whk-<secret>/ - the trailing slash matters,
        # webhookHandler matches against this exact string.
        return f"{base}/whk-{self.webhookPathSecret}/"
    
    ########################################
    def _expectedWebhookPath(self):
        """The path component (only) that the local HTTP handler should accept.
        Includes the leading slash but no host. Used by WebhookHandler to
        reject mis-targeted requests."""
        return f"/whk-{self.webhookPathSecret}/"
    
    ########################################
    def startup(self):
        self.debugLog(u"Monzo Bank Plugin v2.10.2 starting up")
        
        if self.useWebhooks:
            self.startWebhookServer()
        else:
            indigo.server.log("Webhooks disabled - using polling mode", type="Monzo Bank")
        
    ########################################
    def shutdown(self):
        self.debugLog(u"Monzo Bank Plugin shutting down")
        self.stopWebhookServer()
        self.unregisterAllWebhooks()
        
    ########################################
    def startWebhookServer(self):
        """Start the webhook HTTP server. Disabled as of v2.4.9 (see __init__
        comment) - this is a defensive no-op guard in case anything calls it
        directly; self.useWebhooks should already be False."""
        if not self.useWebhooks:
            self.debugLog("startWebhookServer called but webhooks are disabled - ignoring")
            return
        try:
            WebhookHandler.plugin_instance = self
            self.webhook_server = HTTPServer(('', self.webhookPort), WebhookHandler)
            self.webhook_thread = threading.Thread(target=self.webhook_server.serve_forever)
            self.webhook_thread.daemon = True
            self.webhook_thread.start()
            
            local_ip = self.getLocalIP()
            indigo.server.log(f"Webhook server started on port {self.webhookPort}", type="Monzo Bank")
            indigo.server.log(f"Local endpoint: http://{local_ip}:{self.webhookPort}{self._expectedWebhookPath()}", type="Monzo Bank")
            
            if not self.webhookUrl:
                indigo.server.log("⚠️  No public webhook URL configured - webhooks won't work!", type="Monzo Bank")
                indigo.server.log("Configure your public URL in plugin settings", type="Monzo Bank")
            else:
                indigo.server.log(f"Public webhook URL: {self._fullWebhookUrl()}", type="Monzo Bank")
                
        except Exception as e:
            self.errorLog(f"Failed to start webhook server: {str(e)}")
            indigo.server.log("Falling back to polling mode", type="Monzo Bank")
            self.useWebhooks = False
            
    ########################################
    def stopWebhookServer(self):
        """Stop the webhook HTTP server"""
        if self.webhook_server:
            try:
                self.webhook_server.shutdown()
                self.webhook_server.server_close()
                indigo.server.log("Webhook server stopped", type="Monzo Bank")
            except:
                pass
                
    ########################################
    def getLocalIP(self):
        """Get the local IP address"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except:
            return "localhost"
            
    ########################################
    def handleWebhook(self, webhook_data):
        """Process incoming webhook from Monzo"""
        try:
            webhook_type = webhook_data.get("type", "")
            tx_data = webhook_data.get("data", {}) or {}
            account_id = tx_data.get("account_id", "")
            
            self.debugLog(f"Processing webhook: {webhook_type} for account {account_id}")
            
            if webhook_type == "transaction.created":
                # Dedup against the polling path: if polling already saw this
                # tx, don't log it again. Mark it seen now so a polling cycle
                # racing alongside this webhook doesn't double-log either.
                tx_id = tx_data.get("id", "")
                already_logged = False
                if tx_id:
                    if self._isSeenTx(account_id, tx_id):
                        already_logged = True
                    else:
                        self._markTxSeen(account_id, tx_id)
                
                # Log the transaction (if not already logged via polling and
                # any matching device has the toggle on). Do this before
                # triggering balance refreshes so the log line appears in the
                # order the user expects.
                if not already_logged:
                    self._logTransactionFromWebhook(tx_data, account_id)
                    self._fireTransactionMatchesTriggers(tx_data, account_id)
                
                # Update all devices for this account
                for devId, dev_info in list(self.device_dict.items()):
                    dev = dev_info['device']
                    
                    if dev.deviceTypeId == "monzoAccountDevice":
                        dev_account_id = dev.pluginProps.get("accountId", "")
                        if dev_account_id == account_id:
                            self.debugLog(f"Updating account device {dev.name} from webhook")
                            self.updateAccountData(dev)
                            
                    elif dev.deviceTypeId == "monzoPotDevice":
                        account_device_id = dev.pluginProps.get("accountDevice", "")
                        if account_device_id:
                            try:
                                account_dev = indigo.devices[int(account_device_id)]
                                dev_account_id = account_dev.pluginProps.get("accountId", "")
                                if dev_account_id == account_id:
                                    self.debugLog(f"Updating pot device {dev.name} from webhook")
                                    self.updatePotData(dev)
                            except:
                                pass
                                
        except Exception as e:
            self.errorLog(f"Error processing webhook: {str(e)}")
    
    ########################################
    # Transaction logging helpers
    ########################################
    def _isSeenTx(self, account_id, tx_id):
        """Has this transaction ID already been logged for this account?"""
        with self._seen_tx_lock:
            seen = self._seen_tx_ids.get(account_id)
            return seen is not None and tx_id in seen
    
    ########################################
    def _markTxSeen(self, account_id, tx_id):
        """Record that we've processed this transaction ID. Bounded deque
        keeps memory use predictable; 200 IDs per account is more than
        enough headroom even at heavy use."""
        with self._seen_tx_lock:
            seen = self._seen_tx_ids.get(account_id)
            if seen is None:
                seen = deque(maxlen=200)
                self._seen_tx_ids[account_id] = seen
            if tx_id not in seen:
                seen.append(tx_id)
    
    ########################################
    def _seedSeenTxs(self, account_id, tx_ids):
        """First-poll initialisation: silently mark the current transaction
        list as already-seen so we don't spam the log with backfilled history.
        Called only when no IDs have been recorded yet for this account."""
        with self._seen_tx_lock:
            seen = self._seen_tx_ids.get(account_id)
            if seen is None:
                seen = deque(maxlen=200)
                self._seen_tx_ids[account_id] = seen
            for tid in tx_ids:
                if tid not in seen:
                    seen.append(tid)
    
    ########################################
    def _anyDeviceWantsTxLog(self, account_dev):
        """Returns True if this Account device, or any Pot device linked to
        it, has 'Log transactions' enabled. Avoids fetching /transactions
        when nothing would be done with the result."""
        try:
            acct_val = account_dev.pluginProps.get("logTransactions", False)
            self.debugLog(f"_anyDeviceWantsTxLog: account {account_dev.name} logTransactions raw value = {repr(acct_val)} (type: {type(acct_val).__name__})")
            if acct_val:
                return True
            for d in indigo.devices.iter("self.monzoPotDevice"):
                if str(d.pluginProps.get("accountDevice", "")) == str(account_dev.id):
                    if d.pluginProps.get("logTransactions", False):
                        return True
        except Exception as e:
            self.debugLog(f"_anyDeviceWantsTxLog exception: {str(e)}")
        return False
    
    ########################################
    def _pollTransactionsForAccount(self, account_dev, auth_dev, access_token, account_id):
        """Fetch recent transactions for this account, log any we haven't seen
        before via the same _logTransactionFromWebhook formatter, and seed
        the seen-IDs cache silently on the very first poll.
        
        Monzo's /transactions endpoint:
          - GET https://api.monzo.com/transactions?account_id=<id>&limit=<n>
          - Default sort: oldest first, hence we pass `since` to skip old records,
            or just take the tail. We use limit=30 - well above any plausible
            burst of transactions in one polling interval.
          - Note: the dev API restricts /transactions to a 90-day window after
            the user's last interactive auth (a Monzo-imposed regulation). Outside
            that window the call returns 403 with code 'forbidden.verification_required'.
            We treat that as "graceful skip" rather than an error, and log
            once per process so the user knows why polling-mode logging stopped.
        """
        self.debugLog(f"_pollTransactionsForAccount: starting for {account_dev.name}")
        try:
            url = "https://api.monzo.com/transactions"
            headers = {"Authorization": f"Bearer {access_token}"}
            params = {"account_id": account_id, "limit": 30}
            response = requests.get(url, headers=headers, params=params, timeout=10)
            
            self.debugLog(f"_pollTransactionsForAccount: HTTP {response.status_code} from /transactions for {account_dev.name}")
            
            if response.status_code == 403:
                body_text = response.text or ""
                self.debugLog(f"_pollTransactionsForAccount 403 body: {body_text[:300]}")
                # Don't spam this - warn once per account per plugin start
                if not getattr(self, "_tx_403_warned", set()):
                    self._tx_403_warned = set()
                if account_id not in self._tx_403_warned:
                    self._tx_403_warned.add(account_id)
                    if "verification" in body_text.lower():
                        indigo.server.log(
                            f"Transaction polling for {account_dev.name} disabled: Monzo's 90-day "
                            f"verification window has expired. Re-run oauth_helper_v2.py to refresh.",
                            type="Monzo Bank", isError=True)
                    else:
                        indigo.server.log(
                            f"Transaction polling for {account_dev.name} returned 403 - "
                            f"check Monzo OAuth approval status.",
                            type="Monzo Bank", isError=True)
                return
            
            if response.status_code != 200:
                self.debugLog(f"Transaction poll non-200 body: {(response.text or '')[:300]}")
                return
            
            data = response.json()
            transactions = data.get("transactions", []) or []
            self.debugLog(f"_pollTransactionsForAccount: /transactions returned {len(transactions)} entries for {account_dev.name}")
            
            # Dump the full ID list (last 5 only to keep it readable). The newest
            # transactions are at the END of the list (Monzo returns oldest-first).
            if transactions:
                last_5 = transactions[-5:]
                for tx in last_5:
                    self.debugLog(f"  newest tx id={tx.get('id','')} amount={tx.get('amount')} created={tx.get('created','')[:19]} desc={(tx.get('description') or '')[:50]}")
            
            if not transactions:
                self.debugLog(f"_pollTransactionsForAccount: empty list, nothing to do")
                return
            
            # First-time seeding: if we've never seen this account before in
            # this plugin run, mark everything currently visible as seen and
            # log nothing. From the next poll onwards, only new entries log.
            with self._seen_tx_lock:
                first_run = account_id not in self._seen_tx_ids
                seen_count_before = len(self._seen_tx_ids.get(account_id, []))
            
            self.debugLog(f"_pollTransactionsForAccount: first_run={first_run}, already-seen count for this account={seen_count_before}")
            
            if first_run:
                ids = [t.get("id") for t in transactions if t.get("id")]
                self._seedSeenTxs(account_id, ids)
                self.debugLog(f"Transaction polling: seeded {len(ids)} existing tx IDs for {account_dev.name}")
                return
            
            # Subsequent runs: log anything new, oldest first (Monzo returns
            # oldest first by default, which is the natural reading order).
            new_count = 0
            already_seen_count = 0
            no_id_count = 0
            for tx in transactions:
                tx_id = tx.get("id", "")
                if not tx_id:
                    no_id_count += 1
                    continue
                if self._isSeenTx(account_id, tx_id):
                    already_seen_count += 1
                    continue
                # Mark FIRST so a concurrent webhook arrival doesn't double-log
                self._markTxSeen(account_id, tx_id)
                self.debugLog(f"_pollTransactionsForAccount: NEW tx id={tx_id} amount={tx.get('amount')} desc={(tx.get('description') or '')[:60]}")
                # Skip transactions that are still pending/declined - we'll
                # see them again as 'settled' in a future poll. The webhook
                # path uses the same skip via decline_reason.
                self._logTransactionFromWebhook(tx, account_id)
                self._fireTransactionMatchesTriggers(tx, account_id)
                new_count += 1
            
            self.debugLog(f"_pollTransactionsForAccount: summary - new={new_count}, already_seen={already_seen_count}, no_id={no_id_count}")
            
            if new_count:
                self.debugLog(f"Transaction polling logged {new_count} new tx for {account_dev.name}")
                
        except requests.exceptions.RequestException as e:
            self.debugLog(f"Transaction poll network error for {account_dev.name}: {str(e)}")
    
    ########################################
    def _logTransactionFromWebhook(self, tx, account_id):
        """Inspect a transaction.created payload and emit a human-readable log
        line if any matching Account or Pot device has 'Log transactions' on.
        
        NOTE: dedup against _seen_tx_ids is the caller's responsibility -
        both the webhook path (handleWebhook) and the polling path
        (_pollTransactionsForAccount) call into here, and dedup is handled
        by the caller before we get here.
        
        Transaction fields used (Monzo /webhook payload):
          amount: int (pence), negative = outgoing, positive = incoming
          currency: e.g. 'GBP'
          description: free-text; 'pot_xxx' for pot transfers
          merchant: dict or None; .name when present
          metadata.pot_id / metadata.pot_account_id: present for pot transfers
          is_load: true for top-ups/incoming, false for outgoing (some types only)
          decline_reason: present if declined - we skip these
          notes: user notes (rarely set)
        """
        try:
            # Skip declined transactions
            if tx.get("decline_reason"):
                self.debugLog(f"Skipping declined transaction: {tx.get('decline_reason')}")
                return
            
            amount_pence = tx.get("amount", 0)
            if not amount_pence:
                # Zero-amount events (e.g. card check) - nothing useful to log
                return
            
            amount = abs(amount_pence) / 100.0
            currency = tx.get("currency", "GBP")
            symbol = {"GBP": "£", "EUR": "€", "USD": "$"}.get(currency, currency + " ")
            description = (tx.get("description") or "").strip()
            metadata = tx.get("metadata") or {}
            merchant = tx.get("merchant") or {}
            merchant_name = (merchant.get("name") if isinstance(merchant, dict) else "") or ""
            
            # ---- Identify pot transfers ----
            # Outgoing: account -> pot. metadata.pot_id is the destination pot.
            # Incoming: pot -> account (withdrawal). metadata.pot_account_id is source.
            # Description for both starts with 'pot_'.
            pot_id = metadata.get("pot_id") or metadata.get("pot_account_id") or ""
            is_pot_transfer = bool(pot_id) or description.startswith("pot_")
            
            # ---- Find the matching Account and (if pot transfer) Pot device ----
            account_dev = None
            pot_dev = None
            for d in indigo.devices.iter("self.monzoAccountDevice"):
                if d.pluginProps.get("accountId", "") == account_id:
                    account_dev = d
                    break
            
            if is_pot_transfer and pot_id:
                for d in indigo.devices.iter("self.monzoPotDevice"):
                    if d.pluginProps.get("potId", "") == pot_id:
                        pot_dev = d
                        break
            
            account_logs = bool(account_dev and account_dev.pluginProps.get("logTransactions", False))
            pot_logs = bool(pot_dev and pot_dev.pluginProps.get("logTransactions", False))
            
            if not account_logs and not pot_logs:
                # Nothing to do - both toggles off (or no matching devices)
                return
            
            # ---- Build the log line(s) ----
            account_name = account_dev.name if account_dev else "Monzo account"
            pot_name = ""
            if pot_dev:
                pot_name = pot_dev.states.get("potName", "") or pot_dev.name
            
            if is_pot_transfer:
                # Direction: amount_pence < 0 means money leaving the account
                # (so it's going INTO the pot). Positive means leaving the pot.
                if amount_pence < 0:
                    direction_phrase = f"moved into {pot_name or 'pot'}"
                    account_phrase = f"moved from {account_name} to {pot_name or 'pot'}"
                else:
                    direction_phrase = f"withdrawn from {pot_name or 'pot'}"
                    account_phrase = f"moved from {pot_name or 'pot'} to {account_name}"
                
                if account_logs:
                    indigo.server.log(f"{symbol}{amount:.2f} {account_phrase}", type="Monzo Bank")
                if pot_logs:
                    indigo.server.log(f"{symbol}{amount:.2f} {direction_phrase}", type="Monzo Bank")
                return
            
            # ---- Ordinary merchant / transfer transaction ----
            if not account_logs:
                return  # Pot toggle is irrelevant for non-pot transactions
            
            if amount_pence < 0:
                # Money out
                if merchant_name:
                    line = f"{symbol}{amount:.2f} spent at {merchant_name} ({account_name})"
                elif description:
                    line = f"{symbol}{amount:.2f} sent ({description}) ({account_name})"
                else:
                    line = f"{symbol}{amount:.2f} spent ({account_name})"
            else:
                # Money in. Distinguish refunds from normal incoming.
                # A refund is an incoming amount associated with a merchant.
                if merchant_name:
                    line = f"{symbol}{amount:.2f} refund from {merchant_name} ({account_name})"
                elif description:
                    line = f"{symbol}{amount:.2f} received from {description} ({account_name})"
                else:
                    line = f"{symbol}{amount:.2f} received into {account_name}"
            
            indigo.server.log(line, type="Monzo Bank")
            
        except Exception as e:
            self.debugLog(f"Could not log transaction: {str(e)}")
            
    ########################################
    ########################################
    def _find_matching_transaction(self, access_token, account_id, from_date, to_date,
                                    target_amount_pence, name_contains):
        """
        Searches this account's transactions within [from_date, to_date]
        (both inclusive, as plain "YYYY-MM-DD" strings) for the single
        one whose absolute amount (in pence) matches
        target_amount_pence, and - if name_contains is given - whose
        merchant name or description (whichever is present; a bank
        transfer typically has no merchant object at all, only a
        description) contains it, case-insensitive. Returns that
        transaction's own "id", or None if there's no match or more
        than one - an ambiguous match is treated the same as no match
        at all, rather than guessing which one is right.
        """
        url = "https://api.monzo.com/transactions"
        headers = {"Authorization": f"Bearer {access_token}"}
        params = {
            "account_id": account_id,
            "since": f"{from_date}T00:00:00Z",
            "before": f"{to_date}T23:59:59Z",
            "limit": 100,
        }
        response = requests.get(url, headers=headers, params=params, timeout=15)
        response.raise_for_status()
        transactions = response.json().get("transactions", []) or []

        matches = []
        for tx in transactions:
            if tx.get("decline_reason"):
                continue
            if abs(tx.get("amount", 0)) != target_amount_pence:
                continue
            if name_contains:
                merchant = tx.get("merchant") or {}
                merchant_name = (merchant.get("name") if isinstance(merchant, dict) else "") or ""
                description = tx.get("description") or ""
                haystack = f"{merchant_name} {description}".lower()
                if name_contains.lower() not in haystack:
                    continue
            matches.append(tx)

        if len(matches) == 1:
            return matches[0]["id"]
        return None

    @staticmethod
    def _monzoSafeFileName(file_name):
        """Monzo's /attachment/upload rejects file names containing spaces
        (and other punctuation) with 400 "Invalid characters in file name";
        letters, digits, '.', '-' and '_' are accepted. Runs of anything else
        become a single '-', so "AA Invoice 09-12-2026 - TEST - 0.01.pdf"
        is sent as "AA-Invoice-09-12-2026-TEST-0.01.pdf". Only the name sent
        to Monzo changes - the local file is never renamed."""
        stem, ext = os.path.splitext(file_name)
        stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem)
        stem = re.sub(r"-{2,}", "-", stem).strip("-.") or "attachment"
        ext = re.sub(r"[^A-Za-z0-9.]", "", ext)
        return stem + ext

    @staticmethod
    def _raiseForMonzo(response, step):
        """Like raise_for_status(), but keeps Monzo's own error message
        (e.g. "Invalid characters in file name") in the exception."""
        if response.status_code >= 400:
            raise RuntimeError(f"{step} failed: HTTP {response.status_code} - {(response.text or '')[:200]}")

    def _upload_and_attach_file(self, access_token, transaction_id, file_path):
        """
        Uploads the given local file and attaches it to the given
        Monzo transaction id - the three-step process confirmed
        directly against multiple independent Monzo API client
        implementations: request an upload_url/file_url pair, PUT the
        raw bytes to upload_url (direct to storage, not Monzo's own API
        host - no bearer auth needed for this one step), then register
        file_url against the transaction. png/jpg/jpeg/pdf are
        supported - PDF rejection was reported in an old (~7 year old)
        community thread, but more recent (Nov 2026) third-party client
        libraries show a working PDF upload example, so it's accepted
        here too. Raises on any failure, since a silent, partial
        failure here (e.g. uploaded but never registered) would be
        worse than a clear error reaching the caller.
        """
        file_name = os.path.basename(file_path)
        ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
        file_type = {
            "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "pdf": "application/pdf",
        }.get(ext)
        if file_type is None:
            raise ValueError(f"Unsupported file type for '{file_name}' - Monzo's attachment API accepts "
                              f"image types (png/jpg/jpeg) and pdf, not '{ext}'.")

        with open(file_path, "rb") as f:
            file_bytes = f.read()

        headers = {"Authorization": f"Bearer {access_token}"}
        upload_response = requests.post(
            "https://api.monzo.com/attachment/upload",
            headers=headers,
            data={"file_name": self._monzoSafeFileName(file_name), "file_type": file_type,
                  "content_length": str(len(file_bytes))},
            timeout=15,
        )
        self._raiseForMonzo(upload_response, "Requesting upload slot")
        upload_info = upload_response.json()

        put_response = requests.put(
            upload_info["upload_url"],
            data=file_bytes,
            headers={"Content-Type": file_type, "Content-Length": str(len(file_bytes))},
            timeout=30,
        )
        self._raiseForMonzo(put_response, "Uploading file")

        register_response = requests.post(
            "https://api.monzo.com/attachment/register",
            headers=headers,
            data={"external_id": transaction_id, "file_url": upload_info["file_url"], "file_type": file_type},
            timeout=15,
        )
        self._raiseForMonzo(register_response, "Attaching to transaction")

    ########################################
    # Attachment ledger (duplicate-upload protection)
    ########################################
    _ATTACH_LEDGER_MAX = 1000

    def _fileHash(self, file_path):
        """SHA-256 of the file's contents."""
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def _loadAttachLedger(self):
        try:
            return json.loads(self.pluginPrefs.get("attachedFilesLedger", "") or "{}")
        except Exception:
            return {}

    def _attachLedgerEntry(self, file_hash):
        """Return the ledger record for this hash, or None if never attached."""
        with self._attach_ledger_lock:
            return self._loadAttachLedger().get(file_hash)

    def _recordAttachment(self, file_hash, file_path, transaction_id):
        """Record a successful attachment and persist straight away."""
        with self._attach_ledger_lock:
            ledger = self._loadAttachLedger()
            ledger[file_hash] = {
                "file": os.path.basename(file_path),
                "transactionId": transaction_id,
                "attached": datetime.now().isoformat(timespec="seconds"),
            }
            # Keep the ledger bounded - drop the oldest entries first.
            if len(ledger) > self._ATTACH_LEDGER_MAX:
                oldest = sorted(ledger.items(), key=lambda kv: kv[1].get("attached", ""))
                for k, _ in oldest[:len(ledger) - self._ATTACH_LEDGER_MAX]:
                    del ledger[k]
            self.pluginPrefs["attachedFilesLedger"] = json.dumps(ledger)
            try:
                indigo.server.savePluginPrefs()
            except Exception as e:
                self.debugLog(f"Could not save plugin prefs immediately (will save on shutdown): {e}")

    ########################################
    # Trigger event data
    ########################################
    @staticmethod
    def _eventValue(event_data, key):
        """Find `key` in the event_data Indigo passes to an action that ran
        because a trigger fired. Data given via indigo.trigger.execute(...,
        trigger_data=...) ends up in there; searched recursively so it's
        found whether Indigo stores it at the top level or nested."""
        if not event_data:
            return ""
        stack = [event_data]
        while stack:
            cur = stack.pop()
            try:
                items = list(cur.items())
            except Exception:
                continue
            for k, v in items:
                if k == key and v not in (None, ""):
                    return str(v)
                if hasattr(v, "items"):
                    stack.append(v)
        return ""

    def _resolveFromTrigger(self, raw, event_data, key):
        """Resolve an action field that can come from the firing trigger.
        Blank, or the legacy '%%t:...%%' / an '%%e:...%%' token, means "use the
        transaction that fired the trigger" (read from event_data). Anything
        else is treated as a literal or normal %%v:/%%d: substitution.

        Note: '%%t:...%%' is Indigo's *time* substitution, not trigger data -
        earlier versions defaulted these fields to %%t:transactionId%% /
        %%t:amount%%, which never resolved. Existing actions still holding
        those defaults are handled here without needing to be edited."""
        raw = (raw or "").strip()
        if not raw or "%%t:" in raw or "%%e:" in raw:
            return self._eventValue(event_data, key)
        return self.substitute(raw).strip()

    def attachPdfFromFolder(self, action, dev=None, caller_waiting_for_result=None, event_data=None):
        """
        Use as an action of a "Transaction Matches" trigger. Leave the
        Transaction ID and Amount fields blank to use the transaction that
        fired the trigger - read from the event_data Indigo passes in (see
        _resolveFromTrigger). Finds a file in the
        given folder whose name ends with " - <amount>" before its
        extension (e.g. "AA Invoice 26-11-2026 - 4663791 - 943.50.pdf"
        for amount 943.50 - the AA Instructor plugin's own "Fetch
        Franchise Invoice" naming convention, though this isn't tied
        to that plugin specifically - any file ending that way works,
        whatever comes before it and whatever its extension),
        uploads and attaches it to the given transaction. Files already
        attached before (recognised by content hash via the attachment
        ledger, so renames/copies are caught too) are skipped. The file
        is only deleted afterwards if "Delete file after upload" is ticked
        (off by default).
        """
        props = action.props
        delete_after = bool(props.get("deleteAfterUpload", False))
        try:
            transaction_id = self._resolveFromTrigger(props.get("transactionId", ""), event_data, "transactionId")
            amount_str = self._resolveFromTrigger(props.get("amount", ""), event_data, "amount")
            folder_path = self.substitute(props.get("folderPath", "")).strip()
            if not transaction_id or not amount_str:
                self.debugLog(f"Attach PDF From Folder: event_data received = {event_data!r}")
        except Exception as e:
            indigo.server.log(f"Attach PDF From Folder: substitution error: {e}",
                               type="Monzo Bank", isError=True)
            return

        if not transaction_id:
            indigo.server.log("Attach PDF From Folder: no Transaction ID - run it from a "
                               "\"Transaction Matches\" trigger, or enter one.",
                               type="Monzo Bank", isError=True)
            return
        try:
            target_amount = abs(float(amount_str))
        except (ValueError, TypeError):
            indigo.server.log(f"Attach PDF From Folder: invalid Amount '{amount_str}'.",
                               type="Monzo Bank", isError=True)
            return
        if not folder_path or not os.path.isdir(folder_path):
            indigo.server.log(f"Attach PDF From Folder: folder '{folder_path}' doesn't exist.",
                               type="Monzo Bank", isError=True)
            return

        matched_file = None
        matched_hash = None
        already_attached = []
        # Newest file first (by modification time): if several unattached
        # files share the same amount, the most recent one is the invoice
        # that goes with the payment that's just arrived. Alphabetical order
        # isn't usable here - DD-MM-YYYY filenames don't sort by date.
        candidates = []
        for fname in os.listdir(folder_path):
            full_path = os.path.join(folder_path, fname)
            if os.path.isfile(full_path):
                candidates.append((os.path.getmtime(full_path), fname, full_path))
        candidates.sort(reverse=True)
        for _mtime, fname, full_path in candidates:
            stem, _ext = os.path.splitext(fname)
            amount_part = stem.rsplit(" - ", 1)[-1]
            try:
                file_amount = abs(float(amount_part))
            except ValueError:
                continue
            if abs(file_amount - target_amount) >= 0.001:
                continue
            try:
                file_hash = self._fileHash(full_path)
            except Exception as e:
                self.debugLog(f"Attach PDF From Folder: could not read '{fname}': {e}")
                continue
            previous = self._attachLedgerEntry(file_hash)
            if previous:
                already_attached.append((fname, previous))
                continue
            matched_file = full_path
            matched_hash = file_hash
            break

        if matched_file is None:
            if already_attached:
                fname, prev = already_attached[0]
                indigo.server.log(f"Attach PDF From Folder: '{fname}' matches £{target_amount:.2f} but was "
                                   f"already attached on {prev.get('attached', '?')} - skipping, not uploading again.",
                                   type="Monzo Bank")
            else:
                indigo.server.log(f"Attach PDF From Folder: no file in '{folder_path}' matches "
                                   f"£{target_amount:.2f}.", type="Monzo Bank", isError=True)
            return

        auth_dev_id = dev.pluginProps.get("authDevice")
        auth_dev = indigo.devices.get(int(auth_dev_id)) if auth_dev_id else None
        if auth_dev is None:
            indigo.server.log(f"Attach PDF From Folder: '{dev.name}' has no Auth Device configured.",
                               type="Monzo Bank", isError=True)
            return
        access_token = self.getValidAccessToken(auth_dev)
        if not access_token:
            indigo.server.log("Attach PDF From Folder: could not get a valid access token.",
                               type="Monzo Bank", isError=True)
            return

        try:
            self._upload_and_attach_file(access_token, transaction_id, matched_file)
            self._recordAttachment(matched_hash, matched_file, transaction_id)
            indigo.server.log(f"Attached '{os.path.basename(matched_file)}' to the matching transaction.",
                               type="Monzo Bank")
        except Exception as e:
            indigo.server.log(f"Attach PDF From Folder: failed to attach '{matched_file}': {e}",
                               type="Monzo Bank", isError=True)
            return

        if delete_after:
            try:
                os.remove(matched_file)
                indigo.server.log(f"Deleted '{os.path.basename(matched_file)}' after upload.", type="Monzo Bank")
            except Exception as e:
                indigo.server.log(f"Attach PDF From Folder: attached, but could not delete '{matched_file}': {e}",
                                   type="Monzo Bank", isError=True)

    def attachFileToMatchingTransaction(self, action, dev):
        """
        Generic - not tied to any specific other plugin. Every field
        supports Indigo's own %%v:variableId%%/%%d:deviceId:stateId%%
        substitution (via self.substitute below), so any other
        plugin's own Action Group step (or a manually-built one) can
        feed these values in dynamically; this action has no knowledge
        of, or dependency on, where the values actually came from.
        """
        props = action.props
        try:
            from_date = self.substitute(props.get("searchFromDate", "")).strip()
            to_date = self.substitute(props.get("searchToDate", "")).strip()
            amount_str = self.substitute(props.get("matchAmount", "")).strip()
            name_contains = self.substitute(props.get("matchNameContains", "")).strip()
            file_paths_raw = self.substitute(props.get("filePaths", ""))
        except Exception as e:
            indigo.server.log(f"Attach File To Matching Transaction: substitution error: {e}",
                               type="Monzo Bank", isError=True)
            return

        try:
            target_amount_pence = round(abs(float(amount_str)) * 100)
        except (ValueError, TypeError):
            indigo.server.log(f"Attach File To Matching Transaction: invalid amount '{amount_str}'.",
                               type="Monzo Bank", isError=True)
            return

        file_paths = [p.strip() for p in file_paths_raw.replace(",", "\n").split("\n") if p.strip()]
        if not file_paths:
            indigo.server.log("Attach File To Matching Transaction: no file path(s) given.",
                               type="Monzo Bank", isError=True)
            return
        missing = [p for p in file_paths if not os.path.isfile(p)]
        if missing:
            indigo.server.log(f"Attach File To Matching Transaction: file(s) not found: {', '.join(missing)}",
                               type="Monzo Bank", isError=True)
            return

        auth_dev_id = dev.pluginProps.get("authDevice")
        auth_dev = indigo.devices.get(int(auth_dev_id)) if auth_dev_id else None
        if auth_dev is None:
            indigo.server.log(f"Attach File To Matching Transaction: '{dev.name}' has no Auth Device configured.",
                               type="Monzo Bank", isError=True)
            return
        access_token = self.getValidAccessToken(auth_dev)
        if not access_token:
            indigo.server.log("Attach File To Matching Transaction: could not get a valid access token.",
                               type="Monzo Bank", isError=True)
            return

        account_id = dev.pluginProps.get("accountId", "")
        try:
            transaction_id = self._find_matching_transaction(
                access_token, account_id, from_date, to_date, target_amount_pence, name_contains
            )
        except Exception as e:
            indigo.server.log(f"Attach File To Matching Transaction: could not search transactions: {e}",
                               type="Monzo Bank", isError=True)
            return

        if transaction_id is None:
            indigo.server.log(
                f"Attach File To Matching Transaction: no single matching transaction found for "
                f"£{target_amount_pence / 100:.2f} between {from_date} and {to_date}"
                + (f" containing '{name_contains}'" if name_contains else "") + ".",
                type="Monzo Bank", isError=True)
            return

        for file_path in file_paths:
            try:
                file_hash = self._fileHash(file_path)
                previous = self._attachLedgerEntry(file_hash)
                if previous:
                    indigo.server.log(f"Attach File To Matching Transaction: '{os.path.basename(file_path)}' was "
                                       f"already attached on {previous.get('attached', '?')} - skipping, not uploading again.",
                                       type="Monzo Bank")
                    continue
                self._upload_and_attach_file(access_token, transaction_id, file_path)
                self._recordAttachment(file_hash, file_path, transaction_id)
                indigo.server.log(f"Attached '{os.path.basename(file_path)}' to the matching transaction.",
                                   type="Monzo Bank")
            except Exception as e:
                indigo.server.log(f"Attach File To Matching Transaction: failed to attach '{file_path}': {e}",
                                   type="Monzo Bank", isError=True)

    ########################################
    def _fireTransactionMatchesTriggers(self, tx, account_id):
        """
        For every genuinely new transaction on this account (called
        alongside _logTransactionFromWebhook from both the webhook and
        polling paths, right after dedup, so it runs independently of
        the "log transactions to Event Log" toggle): fires every
        configured "Transaction Matches" trigger whose own Account
        matches account_id and whose configured Amount/Name Contains
        criteria (at least one must be set, else it's misconfigured
        and never fires) match this transaction. Amount/Name Contains
        are expanded via self.substitute() before comparing, so either
        can be a literal value or a %%v:variableId%% (or
        %%d:deviceId:stateId%%) reference - lets the Amount track a
        variable something else keeps updated (e.g. a weekly invoice
        total) rather than needing retyping into the trigger by hand
        every time. The matched transaction's own id, amount (as a
        plain "123.45" string) and merchant name/description are
        passed as trigger_data, so a subsequent action in that
        trigger's own Action Group - e.g. "Attach PDF From Folder" -
        reads them from the event_data Indigo hands it, or a user can
        reference them with %%e:"transactionId"%% / %%e:"amount"%% /
        %%e:"description"%%. Declined transactions never match.
        """
        if tx.get("decline_reason"):
            return

        merchant = tx.get("merchant") or {}
        merchant_name = (merchant.get("name") if isinstance(merchant, dict) else "") or ""
        description = tx.get("description") or ""
        haystack = f"{merchant_name} {description}".lower()
        tx_amount_pence = abs(tx.get("amount", 0))
        tx_id = tx.get("id", "")
        if not tx_id:
            return

        for trigger in indigo.triggers:
            if getattr(trigger, "pluginId", None) != self.pluginId:
                continue
            if getattr(trigger, "pluginTypeId", None) != "transactionMatches":
                continue

            props = trigger.pluginProps
            try:
                account_dev = indigo.devices.get(int(props.get("accountDeviceId")))
            except (ValueError, TypeError):
                continue
            if account_dev is None or account_dev.pluginProps.get("accountId", "") != account_id:
                continue

            try:
                match_amount_str = self.substitute(props.get("matchAmount") or "").strip()
                match_name_contains = self.substitute(props.get("matchNameContains") or "").strip()
            except Exception as e:
                indigo.server.log(f"'Transaction Matches' trigger '{trigger.name}': substitution error "
                                   f"in Amount/Name Contains: {e}", type="Monzo Bank", isError=True)
                continue
            if not match_amount_str and not match_name_contains:
                continue  # neither criterion set - misconfigured, never fires

            if match_amount_str:
                try:
                    match_amount_pence = round(abs(float(match_amount_str)) * 100)
                except ValueError:
                    indigo.server.log(f"'Transaction Matches' trigger '{trigger.name}': invalid Amount "
                                       f"'{match_amount_str}'.", type="Monzo Bank", isError=True)
                    continue
                if tx_amount_pence != match_amount_pence:
                    continue

            if match_name_contains and match_name_contains.lower() not in haystack:
                continue

            try:
                indigo.trigger.execute(trigger, trigger_data={
                    "transactionId": tx_id,
                    "amount": f"{tx_amount_pence / 100:.2f}",
                    "description": description or merchant_name,
                })
            except Exception as e:
                indigo.server.log(f"Failed to fire 'Transaction Matches' trigger '{trigger.name}': {e}",
                                   type="Monzo Bank", isError=True)

    def registerWebhook(self, account_id, auth_dev):
        """Register a webhook for an account.
        
        Persists the Monzo-assigned webhook ID onto the owning Account
        device's own pluginProps (registeredWebhookId), not just the
        in-memory self.registered_webhooks dict. The in-memory dict resets
        on every plugin restart, so without this persistence, each restart
        or webhook URL change blindly registered ANOTHER webhook with Monzo
        without ever cleaning up the previous one - this is exactly what
        caused 5 duplicate webhooks to accumulate on one account before
        this fix (Dec 2026 incident: franchise-invoice trigger silently
        stopped firing because Monzo had 5 conflicting registrations, 3 of
        them literal duplicates of a dead URL)."""
        if not self.useWebhooks or not self.webhookUrl:
            return False
            
        try:
            access_token = self.getValidAccessToken(auth_dev)
            if not access_token:
                return False
            
            # Already registered THIS session - nothing to do.
            if account_id in self.registered_webhooks:
                self.debugLog(f"Webhook already registered for account {account_id}")
                return True
            
            # Find the owning Account device so we can read/write its
            # persisted registeredWebhookId prop.
            account_dev = None
            for d in indigo.devices.iter("self.monzoAccountDevice"):
                if d.pluginProps.get("accountId", "") == account_id:
                    account_dev = d
                    break
            
            # Clean up any webhook left over from a previous session or URL
            # change before registering a new one.
            old_webhook_id = account_dev.pluginProps.get("registeredWebhookId", "") if account_dev else ""
            if old_webhook_id:
                try:
                    requests.delete(
                        f"https://api.monzo.com/webhooks/{old_webhook_id}",
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=10)
                    self.debugLog(f"Cleaned up previous webhook {old_webhook_id} for account {account_id}")
                except Exception as e:
                    # Don't block re-registration if cleanup fails (e.g.
                    # already gone) - log and continue.
                    self.debugLog(f"Cleanup of old webhook {old_webhook_id} failed (continuing anyway): {str(e)}")
                
            headers = {"Authorization": f"Bearer {access_token}"}
            data = {
                "account_id": account_id,
                "url": self._fullWebhookUrl()
            }
            
            response = requests.post("https://api.monzo.com/webhooks", 
                                    headers=headers, 
                                    data=data, 
                                    timeout=10)
            
            if response.status_code in [200, 201]:
                webhook_data = response.json()
                webhook_id = webhook_data.get("webhook", {}).get("id", "")
                if webhook_id:
                    self.registered_webhooks[account_id] = webhook_id
                    # Persist so a future restart or URL change can find and
                    # clean this up properly instead of accumulating
                    # duplicates with Monzo.
                    if account_dev:
                        try:
                            new_props = account_dev.pluginProps
                            new_props["registeredWebhookId"] = webhook_id
                            account_dev.replacePluginPropsOnServer(new_props)
                        except Exception as e:
                            self.debugLog(f"Could not persist registeredWebhookId: {str(e)}")
                    indigo.server.log(f"✓ Webhook registered for account {account_id[:20]}...", type="Monzo Bank")
                    # Remove any stale registrations left behind by older
                    # versions of the plugin (safe mode: only ones carrying
                    # this plugin's own /whk- path signature).
                    try:
                        self._cleanupStaleWebhooks(account_id, access_token, keep_id=webhook_id,
                                                   aggressive=False,
                                                   label=account_dev.name if account_dev else account_id)
                    except Exception as e:
                        self.debugLog(f"Stale webhook cleanup failed for {account_id}: {e}")
                    return True
            else:
                # Truncate hard: a Cloudflare rate-limit or error page can be
                # several KB of HTML, which is useless noise in the Event Log.
                self.errorLog(f"Failed to register webhook: {response.status_code} - {(response.text or '')[:200]}")
                return False
                
        except Exception as e:
            self.errorLog(f"Exception registering webhook: {str(e)}")
            return False
            
    ########################################
    def unregisterWebhook(self, account_id, auth_dev):
        """Unregister a webhook for an account. Checks both the in-memory
        cache and the persisted registeredWebhookId prop (the latter
        survives restarts), so a device disable/removal properly cleans up
        Monzo's side even in a fresh session that never re-registered in
        memory."""
        webhook_id = self.registered_webhooks.get(account_id, "")
        
        account_dev = None
        for d in indigo.devices.iter("self.monzoAccountDevice"):
            if d.pluginProps.get("accountId", "") == account_id:
                account_dev = d
                break
        
        if not webhook_id and account_dev:
            webhook_id = account_dev.pluginProps.get("registeredWebhookId", "")
        
        if not webhook_id:
            return
            
        try:
            access_token = self.getValidAccessToken(auth_dev)
            
            if access_token:
                headers = {"Authorization": f"Bearer {access_token}"}
                response = requests.delete(f"https://api.monzo.com/webhooks/{webhook_id}",
                                         headers=headers,
                                         timeout=10)
                
                if response.status_code == 200:
                    self.debugLog(f"Webhook unregistered for account {account_id}")
                    
            if account_id in self.registered_webhooks:
                del self.registered_webhooks[account_id]
            
            # Clear the persisted id too, so we don't try to delete an
            # already-gone webhook again next time.
            if account_dev and account_dev.pluginProps.get("registeredWebhookId", ""):
                try:
                    new_props = account_dev.pluginProps
                    new_props["registeredWebhookId"] = ""
                    account_dev.replacePluginPropsOnServer(new_props)
                except Exception as e:
                    self.debugLog(f"Could not clear persisted registeredWebhookId: {str(e)}")
            
        except Exception as e:
            self.errorLog(f"Error unregistering webhook: {str(e)}")
            
    ########################################
    def unregisterAllWebhooks(self):
        """Unregister all webhooks"""
        for account_id in list(self.registered_webhooks.keys()):
            for devId, dev_info in list(self.device_dict.items()):
                dev = dev_info['device']
                if dev.deviceTypeId == "monzoAccountDevice":
                    dev_account_id = dev.pluginProps.get("accountId", "")
                    if dev_account_id == account_id:
                        auth_device_id = dev.pluginProps.get("authDevice", "")
                        if auth_device_id:
                            try:
                                auth_dev = indigo.devices[int(auth_device_id)]
                                self.unregisterWebhook(account_id, auth_dev)
                            except:
                                pass
                        break
                        
    ########################################
    def deviceStartComm(self, dev):
        self.debugLog(f"Starting device: {dev.name}")
        
        # Self-heal: existing devices created before <UiDisplayStateId> was added
        # to Devices.xml have a blank displayStateId baked in. Indigo doesn't
        # retrofit them from the XML, so we set it explicitly here on first
        # start. This is a one-off correction; once the device record has a
        # non-blank displayStateId, this is a no-op on subsequent starts.
        try:
            if not dev.ownerProps.get("displayStateId") and not getattr(dev, "displayStateId", ""):
                self.debugLog(f"Setting displayStateId='status' on {dev.name}")
                dev.stateListOrDisplayStateIdChanged()
        except Exception as e:
            self.debugLog(f"Could not refresh displayStateId for {dev.name}: {str(e)}")
        
        if dev.deviceTypeId == "monzoAuthDevice":
            dev.updateStateOnServer("status", "Connected")
            dev.updateStateOnServer("lastUpdate", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self.device_dict[dev.id] = {
                'device': dev,
                'thread': None
            }
            
        elif dev.deviceTypeId == "monzoAccountDevice":
            # Register webhook if enabled
            account_id = dev.pluginProps.get("accountId", "")
            auth_device_id = dev.pluginProps.get("authDevice", "")
            
            if self.useWebhooks and self.webhookUrl and account_id and auth_device_id:
                try:
                    # Small stagger: Indigo calls deviceStartComm for every
                    # enabled device in a tight sequence at plugin startup, so
                    # with several Account devices this could otherwise fire a
                    # burst of near-simultaneous registration requests at
                    # Monzo. The underlying stale-token bug that caused the
                    # Oct 2026 Cloudflare rate-limit incident is fixed, but a
                    # small gap here is cheap, harmless insurance against ever
                    # repeating it.
                    with self._webhook_reg_stagger_lock:
                        elapsed = time.time() - self._last_webhook_reg_time
                        if elapsed < 1.0:
                            time.sleep(1.0 - elapsed)
                        self._last_webhook_reg_time = time.time()
                    auth_dev = indigo.devices[int(auth_device_id)]
                    self.registerWebhook(account_id, auth_dev)
                except:
                    pass
            
            # Start polling thread (fallback)
            self.device_dict[dev.id] = {
                'device': dev,
                'thread': threading.Thread(target=self.updateAccountLoop, args=(dev.id,))
            }
            self.device_dict[dev.id]['thread'].daemon = True
            self.device_dict[dev.id]['thread'].start()
            
            # Initial update
            self.updateAccountData(dev)
            
        elif dev.deviceTypeId == "monzoPotDevice":
            # Start polling thread
            self.device_dict[dev.id] = {
                'device': dev,
                'thread': threading.Thread(target=self.updatePotLoop, args=(dev.id,))
            }
            self.device_dict[dev.id]['thread'].daemon = True
            self.device_dict[dev.id]['thread'].start()
            
            # Initial update
            self.updatePotData(dev)
            
    ########################################
    # Props written by the plugin itself for internal bookkeeping. Changing
    # these must NOT restart the device: by default Indigo restarts a device
    # (deviceStopComm + deviceStartComm) whenever its pluginProps change.
    # registerWebhook() persists registeredWebhookId and unregisterWebhook()
    # clears it, while start/stop call register/unregister - so without this,
    # each write restarted the device, which re-registered/unregistered, which
    # wrote the prop again: an endless "Webhook registered" loop.
    _INTERNAL_PROPS = ("registeredWebhookId",)

    def didDeviceCommPropertyChange(self, origDev, newDev):
        orig = {k: v for k, v in origDev.pluginProps.items() if k not in self._INTERNAL_PROPS}
        new = {k: v for k, v in newDev.pluginProps.items() if k not in self._INTERNAL_PROPS}
        return orig != new

    ########################################
    def deviceStopComm(self, dev):
        self.debugLog(f"Stopping device: {dev.name}")
        
        if dev.deviceTypeId == "monzoAccountDevice":
            account_id = dev.pluginProps.get("accountId", "")
            auth_device_id = dev.pluginProps.get("authDevice", "")
            if account_id and auth_device_id:
                try:
                    auth_dev = indigo.devices[int(auth_device_id)]
                    self.unregisterWebhook(account_id, auth_dev)
                except:
                    pass
        
        if dev.id in self.device_dict:
            del self.device_dict[dev.id]
            
    ########################################
    def updateAccountLoop(self, devId):
        """Polling loop for updating account (fallback)"""
        while devId in self.device_dict:
            try:
                dev = indigo.devices[devId]
                self.updateAccountData(dev)
            except Exception as e:
                self.errorLog(f"Error updating account {devId}: {str(e)}")
                
            time.sleep(self.updateFrequency * 60)
            
    ########################################
    def updatePotLoop(self, devId):
        """Polling loop for updating pot (fallback)"""
        while devId in self.device_dict:
            try:
                dev = indigo.devices[devId]
                self.updatePotData(dev)
            except Exception as e:
                self.errorLog(f"Error updating pot {devId}: {str(e)}")
                
            time.sleep(self.updateFrequency * 60)
    
    ########################################
    def _logTransientApiError(self):
        """Log a single rate-limited 'transient connectivity issue' line.
        Used when Monzo returns 401/5xx or the network blips. Multiple
        devices polling can produce a flurry of these in quick succession;
        without rate-limiting we'd spam the log. Once per 10 minutes is
        plenty to know something's wrong.
        
        Returns True if the message was actually logged this call (caller
        can use this to decide whether to also debug-log details), False
        if rate-limited."""
        current_time = time.time()
        if current_time - self._last_transient_error_time >= self._transient_error_interval:
            self._last_transient_error_time = current_time
            indigo.server.log("Transient connectivity issue talking to Monzo - will retry on next update", type="Monzo Bank")
            return True
        return False
    
    ########################################
    def showAuthRequiredBanner(self):
        """Show the 'authentication required' banner, rate-limited to once per
        token_error_interval seconds to avoid log spam across multiple devices."""
        current_time = time.time()
        if current_time - self.last_token_error_time >= self.token_error_interval:
            self.last_token_error_time = current_time
            indigo.server.log("=" * 70, type="Monzo Bank", isError=True)
            indigo.server.log("⚠️  AUTHENTICATION REQUIRED", type="Monzo Bank", isError=True)
            indigo.server.log("=" * 70, type="Monzo Bank", isError=True)
            indigo.server.log("Your OAuth tokens have been rejected by Monzo.", type="Monzo Bank", isError=True)
            indigo.server.log("", type="Monzo Bank")
            indigo.server.log("To fix this:", type="Monzo Bank")
            indigo.server.log("1. Run: python3 oauth_helper_v2.py", type="Monzo Bank")
            indigo.server.log("2. Copy the new Access Token and Refresh Token", type="Monzo Bank")
            indigo.server.log("3. Edit your Monzo Authentication device in Indigo", type="Monzo Bank")
            indigo.server.log("4. Paste the new tokens and save", type="Monzo Bank")
            indigo.server.log("5. Open the Monzo mobile app and tap 'Approve' on the OAuth prompt", type="Monzo Bank")
            indigo.server.log("", type="Monzo Bank")
            indigo.server.log("(This message will repeat every 6 hours until fixed)", type="Monzo Bank")
            indigo.server.log("=" * 70, type="Monzo Bank", isError=True)
    
    ########################################
    def getValidAccessToken(self, auth_dev):
        """Get a valid access token, refreshing if necessary.
        
        Behaviour:
        - If tokenExpires is set and we're within 5 minutes of expiry, refresh proactively.
        - If tokenExpires is missing/unparseable, ASSUME the access token is valid
          (don't pre-emptively refresh — let the API tell us via 401 if it's not).
          This also self-heals by writing tokenExpires on the next successful refresh.
        - If a refresh attempt fails, fall through and return the existing access token
          anyway. It might still be valid; the caller can detect a real auth failure
          via HTTP 401 and surface the error then.
        """
        try:
            access_token = auth_dev.pluginProps.get("accessToken", None)
            if not access_token:
                return None
                
            needs_refresh = False
            token_expires = auth_dev.pluginProps.get("tokenExpires", None)
            
            if token_expires:
                try:
                    expires_dt = datetime.fromisoformat(token_expires)
                    if datetime.now() >= expires_dt - timedelta(minutes=5):
                        needs_refresh = True
                        self.debugLog("Token expired or expiring soon")
                except Exception as e:
                    self.debugLog(f"Error parsing token expiry: {str(e)} - assuming token is valid for now")
                    # Don't force refresh - let API decide via 401 if needed
            else:
                # No expiry recorded (e.g. tokens just pasted in manually).
                # Assume valid; the next successful refresh will populate this.
                self.debugLog("No token expiry recorded - assuming current access token is valid")
                
            if needs_refresh:
                self.debugLog("Attempting to refresh access token...")
                if self.refreshAccessToken(auth_dev):
                    access_token = auth_dev.pluginProps.get("accessToken")
                    return access_token
                else:
                    # Refresh failed - but the existing access token MIGHT still be valid.
                    # Return it and let the caller hit the API; a real 401 will surface
                    # an auth error properly. Only show the "auth required" banner if we
                    # have no access token to fall back to.
                    self.debugLog("Token refresh failed - falling through with existing access token")
                    return access_token
                    
            return access_token
            
        except Exception as e:
            self.errorLog(f"Error getting valid access token: {str(e)}")
            return None
            
    ########################################
    def updateAccountData(self, dev):
        """Update balance information for an account"""
        try:
            auth_device_id = dev.pluginProps.get("authDevice", None)
            if not auth_device_id:
                self.errorLog(f"No auth device configured for {dev.name}")
                return
                
            auth_dev = indigo.devices[int(auth_device_id)]
            access_token = self.getValidAccessToken(auth_dev)
            
            if not access_token:
                # Token error already logged by getValidAccessToken with rate limiting
                dev.updateStateOnServer("status", "Auth Required")
                return
                    
            account_id = dev.pluginProps.get("accountId", None)
            if not account_id or account_id == "none":
                self.errorLog(f"No account ID configured for {dev.name}")
                return
                
            headers = {"Authorization": f"Bearer {access_token}"}
            balance_url = f"https://api.monzo.com/balance?account_id={account_id}"
            
            self.debugLog(f"Fetching balance for account {account_id}")
            response = requests.get(balance_url, headers=headers, timeout=10)
            
            if response.status_code == 401:
                self.debugLog(f"401 from balance endpoint - access token rejected")
                # Try a refresh to recover; if it works, retry the call once.
                if self.refreshAccessToken(auth_dev):
                    access_token = auth_dev.pluginProps.get("accessToken")
                    headers = {"Authorization": f"Bearer {access_token}"}
                    response = requests.get(balance_url, headers=headers, timeout=10)
                else:
                    self.showAuthRequiredBanner()
                    dev.updateStateOnServer("status", "Auth Required")
                    return
            
            if response.status_code == 403:
                # 403 from Monzo usually means the user hasn't tapped "Approve"
                # in the mobile app after a fresh OAuth grant.
                self.errorLog("Monzo returned 403 - open the Monzo mobile app and tap 'Approve' on the OAuth prompt, then retry.")
                dev.updateStateOnServer("status", "Approve in App")
                return
            
            if response.status_code != 200:
                # Quiet rate-limited "transient" log line (covers 401 after a
                # failed-refresh retry, 5xx, or odd 4xx). Full details visible
                # at debug level if the user has it enabled.
                self.debugLog(f"Balance fetch non-200: {response.status_code} - {response.text[:200]}")
                self._logTransientApiError()
                dev.updateStateOnServer("status", "Connection Issue")
                return
                
            balance_data = response.json()
            
            balance = balance_data.get("balance", 0) / 100.0
            total_balance = balance_data.get("total_balance", 0) / 100.0
            spend_today = balance_data.get("spend_today", 0) / 100.0
            currency = balance_data.get("currency", "GBP")
            
            # Numeric states + formatted £X.XX display strings.
            # Storing as Number means triggers like "balance < 100" work correctly.
            # uiValue is what shows up in the State column / inspector.
            dev.updateStateOnServer("balance", balance, decimalPlaces=2,
                                    uiValue=f"£{balance:.2f}")
            dev.updateStateOnServer("totalBalance", total_balance, decimalPlaces=2,
                                    uiValue=f"£{total_balance:.2f}")
            dev.updateStateOnServer("spendToday", spend_today, decimalPlaces=2,
                                    uiValue=f"£{spend_today:.2f}")
            dev.updateStateOnServer("currency", currency)
            
            # Compute balance + estimated APR. APR is a per-device user-supplied
            # field. Empty / non-numeric = no adjustment, balanceWithEstApr just
            # mirrors balance. This is a sanity-check estimate, NOT what the
            # Monzo app shows for Flex accounts (see CHANGELOG / readme).
            apr_str = (dev.pluginProps.get("estApr", "") or "").strip()
            apr_value = None
            if apr_str:
                try:
                    apr_value = float(apr_str)
                except ValueError:
                    self.debugLog(f"Could not parse APR '{apr_str}' on {dev.name} - ignoring")
                    apr_value = None
            
            if apr_value is not None and apr_value != 0:
                balance_with_apr = balance * (1 + apr_value / 100.0)
            else:
                balance_with_apr = balance
            dev.updateStateOnServer("balanceWithEstApr", balance_with_apr, decimalPlaces=2,
                                    uiValue=f"£{balance_with_apr:.2f}")
            
            # 'status' is the device's primary state (what shows in the State
            # column for the device itself).
            #   Plugin-level "Show balance in State column" OFF -> "Connected"
            #   Otherwise: show balance, optionally APR-adjusted per device toggle
            if not self.showBalanceInState:
                dev.updateStateOnServer("status", "Connected")
            elif apr_value is not None and apr_value != 0 and dev.pluginProps.get("showAprInState", True):
                dev.updateStateOnServer("status", f"£{balance_with_apr:.2f}")
            else:
                dev.updateStateOnServer("status", f"£{balance:.2f}")
            
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOn)
            
            current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            dev.updateStateOnServer("lastUpdate", current_time)
            auth_dev.updateStateOnServer("lastUpdate", current_time)
            
            # Polling-based transaction log (fallback when webhooks aren't
            # delivering). Only runs if this account device, or any pot device
            # linked to it, has 'Log transactions' enabled. Webhook-delivered
            # transactions are recorded in _seen_tx_ids and skipped here, so
            # the two paths don't double-log.
            self.debugLog(f"About to check tx-log toggle for {dev.name}")
            if self._anyDeviceWantsTxLog(dev):
                self.debugLog(f"Tx-log toggle ON for {dev.name} - polling /transactions")
                try:
                    self._pollTransactionsForAccount(dev, auth_dev, access_token, account_id)
                except Exception as e:
                    self.debugLog(f"Transaction poll failed for {dev.name}: {str(e)}")
            else:
                self.debugLog(f"Tx-log toggle OFF for {dev.name} - skipping tx poll")
            
        except requests.exceptions.ConnectionError as e:
            # Network/DNS error - log once and continue
            self.debugLog(f"Network error updating account {dev.name}: {str(e)}")
            indigo.server.log(f"Network connection issue - will retry on next update", type="Monzo Bank")
        except requests.exceptions.Timeout:
            self.debugLog(f"Timeout updating account {dev.name}")
            indigo.server.log(f"Request timeout - will retry on next update", type="Monzo Bank")
        except Exception as e:
            self.errorLog(f"Exception in updateAccountData: {str(e)}")
            import traceback
            self.errorLog(traceback.format_exc())
            dev.updateStateOnServer("status", "Error")
            
    ########################################
    def updatePotData(self, dev):
        """Update balance information for a pot"""
        try:
            account_device_id = dev.pluginProps.get("accountDevice", None)
            if not account_device_id:
                self.errorLog(f"No account device configured for {dev.name}")
                return
                
            account_dev = indigo.devices[int(account_device_id)]
            auth_device_id = account_dev.pluginProps.get("authDevice", None)
            
            if not auth_device_id:
                self.errorLog(f"Account device has no auth device configured")
                return
                
            auth_dev = indigo.devices[int(auth_device_id)]
            access_token = self.getValidAccessToken(auth_dev)
            
            if not access_token:
                # Token error already logged by getValidAccessToken with rate limiting
                dev.updateStateOnServer("status", "Auth Required")
                return
                
            account_id = account_dev.pluginProps.get("accountId", None)
            pot_id = dev.pluginProps.get("potId", None)
            
            if not account_id or account_id == "none":
                self.errorLog(f"Account device has no account ID")
                return
                
            if not pot_id or pot_id == "none":
                self.errorLog(f"No pot ID configured for {dev.name}")
                return
                
            headers = {"Authorization": f"Bearer {access_token}"}
            pots_url = f"https://api.monzo.com/pots?current_account_id={account_id}"
            
            self.debugLog(f"Fetching pots for account {account_id}")
            response = requests.get(pots_url, headers=headers, timeout=10)
            
            if response.status_code == 401:
                self.debugLog(f"401 from pots endpoint - access token rejected")
                if self.refreshAccessToken(auth_dev):
                    access_token = auth_dev.pluginProps.get("accessToken")
                    headers = {"Authorization": f"Bearer {access_token}"}
                    response = requests.get(pots_url, headers=headers, timeout=10)
                else:
                    self.showAuthRequiredBanner()
                    dev.updateStateOnServer("status", "Auth Required")
                    return
            
            if response.status_code == 403:
                self.errorLog("Monzo returned 403 - open the Monzo mobile app and tap 'Approve' on the OAuth prompt, then retry.")
                dev.updateStateOnServer("status", "Approve in App")
                return
            
            if response.status_code != 200:
                self.debugLog(f"Pots fetch non-200: {response.status_code} - {response.text[:200]}")
                self._logTransientApiError()
                dev.updateStateOnServer("status", "Connection Issue")
                return
                
            pots_data = response.json()
            pots = pots_data.get("pots", [])
            
            pot = None
            for p in pots:
                if p.get("id") == pot_id:
                    pot = p
                    break
                    
            if not pot:
                self.errorLog(f"Pot {pot_id} not found in account")
                dev.updateStateOnServer("status", "Error: Pot Not Found")
                return
                
            if pot.get("deleted", False):
                dev.updateStateOnServer("status", "Pot Deleted")
                return
                
            pot_name = pot.get("name", "Unknown")
            pot_balance = pot.get("balance", 0) / 100.0
            currency = pot.get("currency", "GBP")
            created = pot.get("created", "")
            updated = pot.get("updated", "")
            
            if created:
                try:
                    created_dt = datetime.fromisoformat(created.replace('Z', '+00:00'))
                    created = created_dt.strftime("%Y-%m-%d %H:%M:%S")
                except:
                    pass
                    
            if updated:
                try:
                    updated_dt = datetime.fromisoformat(updated.replace('Z', '+00:00'))
                    updated = updated_dt.strftime("%Y-%m-%d %H:%M:%S")
                except:
                    pass
            
            dev.updateStateOnServer("potName", pot_name)
            dev.updateStateOnServer("balance", pot_balance, decimalPlaces=2,
                                    uiValue=f"£{pot_balance:.2f}")
            dev.updateStateOnServer("currency", currency)
            
            if self.showBalanceInState:
                dev.updateStateOnServer("status", f"£{pot_balance:.2f}")
            else:
                # When hidden, fall back to the pot's own name for context
                dev.updateStateOnServer("status", pot_name if pot_name else "Pot")
            
            dev.updateStateOnServer("created", created)
            dev.updateStateOnServer("updated", updated)
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOn)
            
            current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            dev.updateStateOnServer("lastUpdate", current_time)
            auth_dev.updateStateOnServer("lastUpdate", current_time)
            
        except requests.exceptions.ConnectionError as e:
            # Network/DNS error - log once and continue
            self.debugLog(f"Network error updating pot {dev.name}: {str(e)}")
            indigo.server.log(f"Network connection issue - will retry on next update", type="Monzo Bank")
        except requests.exceptions.Timeout:
            self.debugLog(f"Timeout updating pot {dev.name}")
            indigo.server.log(f"Request timeout - will retry on next update", type="Monzo Bank")
        except Exception as e:
            self.errorLog(f"Exception in updatePotData: {str(e)}")
            import traceback
            self.errorLog(traceback.format_exc())
            dev.updateStateOnServer("status", "Error")
            
    ########################################
    def _getRefreshLock(self, auth_device_id):
        """Lazily create and return the threading.Lock for this Auth device id."""
        with self._refresh_locks_guard:
            lock = self._refresh_locks.get(auth_device_id)
            if lock is None:
                lock = threading.Lock()
                self._refresh_locks[auth_device_id] = lock
            return lock
    
    ########################################
    def refreshAccessToken(self, auth_dev):
        """Refresh the OAuth access token.
        
        Concurrency: serialised per Auth device via a threading.Lock. Without
        this, two polling threads can race on /oauth2/token and corrupt the
        saved refresh_token, since Monzo refresh tokens are single-use.
        
        Defensive writes: if Monzo's response is missing fields (e.g. an error
        body), we never overwrite stored tokens with None - we return False
        and leave the existing values intact.
        """
        lock = self._getRefreshLock(auth_dev.id)
        with lock:
            try:
                # Re-read the device from indigo.devices[] inside the lock.
                # While we were waiting on the lock, another thread may have
                # just successfully refreshed - if so, our caller will pick up
                # the new tokens via getValidAccessToken's next call. We still
                # do our own refresh attempt, but with the freshest credentials.
                try:
                    auth_dev = indigo.devices[auth_dev.id]
                except Exception:
                    self.errorLog("refreshAccessToken: auth device no longer exists")
                    return False
                
                # If a different thread refreshed while we were waiting for the
                # lock, tokenExpires will now be in the future. Skip our own
                # refresh attempt - no point burning the new refresh_token
                # immediately for no benefit.
                token_expires = auth_dev.pluginProps.get("tokenExpires", "")
                if token_expires:
                    try:
                        expires_dt = datetime.fromisoformat(token_expires)
                        if datetime.now() < expires_dt - timedelta(minutes=5):
                            self.debugLog("Token already refreshed by another thread - skipping")
                            return True
                    except Exception:
                        pass  # Unparseable - fall through and refresh
                
                refresh_token = auth_dev.pluginProps.get("refreshToken", None)
                client_id = auth_dev.pluginProps.get("clientId", None)
                client_secret = auth_dev.pluginProps.get("clientSecret", None)
                
                missing = []
                if not refresh_token:
                    missing.append("refreshToken")
                if not client_id:
                    missing.append("clientId")
                if not client_secret:
                    missing.append("clientSecret")
                if missing:
                    # Rate-limit this noise. Without limiting, every Account/Pot
                    # polling thread on every cycle will fire this. Once per 6h
                    # is enough to know the user needs to re-auth.
                    current_time = time.time()
                    if current_time - self.last_token_error_time >= self.token_error_interval:
                        self.last_token_error_time = current_time
                        self.errorLog(f"Cannot refresh token - missing on auth device: {', '.join(missing)}")
                    else:
                        self.debugLog(f"Cannot refresh token - missing on auth device: {', '.join(missing)} (rate-limited)")
                    return False
                
                token_url = "https://api.monzo.com/oauth2/token"
                data = {
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token
                }
                
                response = requests.post(token_url, data=data, timeout=10)
                
                if response.status_code != 200:
                    # IMPORTANT: do NOT touch the saved props on a non-200 response.
                    # Old behaviour was to call .get() with no default, which returns
                    # None on missing keys, which then blanked refreshToken in props.
                    self.debugLog(f"Token refresh failed: {response.status_code} - {response.text}")
                    return False
                
                token_data = response.json()
                new_access_token = token_data.get("access_token")
                new_refresh_token = token_data.get("refresh_token")
                expires_in = token_data.get("expires_in", 21600)
                
                # Defensive: only update fields where Monzo actually returned a
                # real value. If a field is missing/empty we keep the existing
                # value rather than blanking it. This prevents the historic
                # "refreshToken got cleared" bug from ever recurring even if
                # Monzo's response shape changes or an edge case slips through.
                new_props = auth_dev.pluginProps
                if new_access_token:
                    new_props["accessToken"] = new_access_token
                else:
                    self.errorLog("Refresh returned 200 but no access_token field - keeping previous tokens, not saving anything")
                    return False
                
                if new_refresh_token:
                    new_props["refreshToken"] = new_refresh_token
                else:
                    # Refresh tokens MUST be returned by Monzo on a 200 (since
                    # they're single-use). If we got a 200 with no refresh_token
                    # something is very wrong. Log loudly and don't save - we
                    # want to keep the old refresh token even though it may
                    # already have been consumed, because losing it strands us.
                    self.errorLog("Refresh returned 200 but no refresh_token field - this should never happen. Not saving.")
                    return False
                
                expires_dt = datetime.now() + timedelta(seconds=expires_in)
                new_props["tokenExpires"] = expires_dt.isoformat()
                
                auth_dev.replacePluginPropsOnServer(new_props)
                
                self.debugLog(f"Access token refreshed successfully (expires in {expires_in}s)")
                return True
                
            except Exception as e:
                self.errorLog(f"Exception refreshing token: {str(e)}")
                return False
            
    ########################################
    # Actions
    ########################################
    def refreshAccount(self, action):
        """Action to manually refresh account data"""
        dev = indigo.devices[action.deviceId]
        self.debugLog(f"Manual refresh requested for {dev.name}")
        
        if dev.deviceTypeId == "monzoAccountDevice":
            self.updateAccountData(dev)
        elif dev.deviceTypeId == "monzoPotDevice":
            self.updatePotData(dev)
        
    ########################################
    def refreshPots(self, action):
        """Action to refresh pots"""
        dev = indigo.devices[action.deviceId]
        self.debugLog(f"Manual pot refresh requested for {dev.name}")
        
        if dev.deviceTypeId == "monzoPotDevice":
            self.updatePotData(dev)
        
    ########################################
    # Config callbacks
    ########################################
    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        """Validate device configuration"""
        errorDict = indigo.Dict()
        
        if typeId == "monzoAuthDevice":
            if not valuesDict.get("clientId"):
                errorDict["clientId"] = "Client ID is required"
            if not valuesDict.get("clientSecret"):
                errorDict["clientSecret"] = "Client Secret is required"
            
            # If the user has pasted in tokens but tokenExpires is empty
            # (e.g. tokens just came from oauth_helper_v2.py), populate
            # tokenExpires with a sensible default of 28 hours from now (matches
            # Monzo's typical access token lifetime) so the plugin doesn't
            # immediately try to refresh a perfectly good token.
            if valuesDict.get("accessToken") and not valuesDict.get("tokenExpires"):
                expires_dt = datetime.now() + timedelta(hours=28)
                valuesDict["tokenExpires"] = expires_dt.isoformat()
                self.debugLog(f"Set tokenExpires to {valuesDict['tokenExpires']}")
            
            # After save, ping Monzo's /ping/whoami with the new access token
            # to check whether the user needs to tap "Approve" in the Monzo app.
            # Only show the reminder banner if we actually get a 403 - saves
            # noise on the vast majority of saves where the user has already
            # approved (or is just re-saving an existing configured device).
            access_token = valuesDict.get("accessToken", "")
            if access_token:
                try:
                    check_response = requests.get(
                        "https://api.monzo.com/ping/whoami",
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=5,
                    )
                    if check_response.status_code == 403:
                        indigo.server.log("=" * 70, type="Monzo Bank", isError=True)
                        indigo.server.log("⚠️  REMINDER: Open the Monzo mobile app and tap 'Approve'", type="Monzo Bank", isError=True)
                        indigo.server.log("    on the OAuth prompt. Without this, every API call will", type="Monzo Bank", isError=True)
                        indigo.server.log("    return 403. Use Test Connection to verify once approved.", type="Monzo Bank", isError=True)
                        indigo.server.log("=" * 70, type="Monzo Bank", isError=True)
                    elif check_response.status_code == 200:
                        # Silent success - user already approved (or is re-saving)
                        self.debugLog("Post-save connection check: OK")
                    else:
                        # Something else (401, network hiccup, etc.). Say
                        # something quiet rather than staying silent, so the
                        # user has a nudge to run Test Connection if things
                        # aren't working - but don't scream 'ERROR'.
                        self.debugLog(f"Post-save connection check: HTTP {check_response.status_code}")
                        indigo.server.log(
                            f"Could not verify tokens after save (HTTP {check_response.status_code}). Use Test Connection if things look off.",
                            type="Monzo Bank",
                        )
                except Exception as e:
                    # Network error, timeout - don't block the save, just note it
                    self.debugLog(f"Post-save connection check exception: {str(e)}")
                    indigo.server.log(
                        "Could not verify tokens after save (network error). Use Test Connection if things look off.",
                        type="Monzo Bank",
                    )
                
        elif typeId == "monzoAccountDevice":
            if not valuesDict.get("authDevice") or valuesDict.get("authDevice") == "":
                errorDict["authDevice"] = "You must select an auth device"
            if not valuesDict.get("accountId") or valuesDict.get("accountId") == "none":
                errorDict["accountId"] = "You must select an account"
            apr = (valuesDict.get("estApr", "") or "").strip()
            if apr:
                try:
                    float(apr)
                except ValueError:
                    errorDict["estApr"] = "APR must be a number (e.g. 30 or 30.5), or blank"
                
        elif typeId == "monzoPotDevice":
            if not valuesDict.get("accountDevice") or valuesDict.get("accountDevice") == "":
                errorDict["accountDevice"] = "You must select an account device"
            if not valuesDict.get("potId") or valuesDict.get("potId") == "none":
                errorDict["potId"] = "You must select a pot"
                
        if len(errorDict) > 0:
            return (False, valuesDict, errorDict)
            
        return (True, valuesDict)
        
    ########################################
    def getAuthDeviceList(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Return list of auth devices for menu"""
        device_list = []
        for dev in indigo.devices.iter("self.monzoAuthDevice"):
            device_list.append((str(dev.id), dev.name))
        return device_list
        
    ########################################
    def getAccountDeviceList(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Return list of account devices for menu"""
        device_list = []
        for dev in indigo.devices.iter("self.monzoAccountDevice"):
            device_list.append((str(dev.id), dev.name))
        return device_list
        
    ########################################
    def getAccountList(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Fetch account list from Monzo API"""
        account_list = []
        
        try:
            auth_device_id = valuesDict.get("authDevice", None)
            if not auth_device_id or auth_device_id == "":
                return []
                
            try:
                auth_dev = indigo.devices[int(auth_device_id)]
            except:
                return [("none", "Invalid auth device")]
            
            access_token = auth_dev.pluginProps.get("accessToken", None)
            
            if not access_token or access_token == "":
                return [("none", "No access token available")]
                
            headers = {"Authorization": f"Bearer {access_token}"}
            response = requests.get("https://api.monzo.com/accounts", headers=headers, timeout=10)
            
            if response.status_code == 200:
                accounts_data = response.json()
                for account in accounts_data.get("accounts", []):
                    account_id = account.get("id", "")
                    account_type = account.get("type", "")
                    
                    if account.get("closed", False):
                        continue
                    
                    if account_type == "uk_retail":
                        friendly_name = "Current Account"
                    elif account_type == "uk_retail_joint":
                        friendly_name = "Joint Account"
                    elif account_type == "uk_monzo_flex":
                        friendly_name = "Monzo Flex"
                    elif account_type == "uk_monzo_flex_backing_loan":
                        friendly_name = "Flex Credit"
                    elif account_type == "uk_business":
                        friendly_name = "Business Account"
                    elif "reward" in account_type.lower():
                        friendly_name = "Rewards"
                    else:
                        friendly_name = account.get("description", account_type.replace("_", " ").title())
                    
                    account_number = account.get("account_number", "")
                    if account_number and len(account_number) >= 4:
                        friendly_name += f" (••{account_number[-4:]})"
                    
                    if account_id:
                        account_list.append((str(account_id), friendly_name))
            else:
                error_msg = f"Error: {response.status_code}"
                if response.status_code == 403:
                    error_msg = "Error: Insufficient permissions"
                return [("none", error_msg)]
                
        except Exception as e:
            self.errorLog(f"Error fetching account list: {str(e)}")
            return [("none", "Error fetching accounts")]
            
        if len(account_list) == 0:
            return [("none", "No active accounts found")]
            
        return account_list
    
    ########################################
    def getPotList(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Fetch pot list from Monzo API"""
        pot_list = []
        
        try:
            account_device_id = valuesDict.get("accountDevice", None)
            if not account_device_id or account_device_id == "":
                return []
                
            try:
                account_dev = indigo.devices[int(account_device_id)]
            except:
                return [("none", "Invalid account device")]
            
            auth_device_id = account_dev.pluginProps.get("authDevice", None)
            if not auth_device_id:
                return [("none", "Account device has no auth device")]
                
            auth_dev = indigo.devices[int(auth_device_id)]
            access_token = auth_dev.pluginProps.get("accessToken", None)
            
            if not access_token:
                return [("none", "No access token available")]
                
            account_id = account_dev.pluginProps.get("accountId", None)
            if not account_id or account_id == "none":
                return [("none", "Account device has no account selected")]
                
            headers = {"Authorization": f"Bearer {access_token}"}
            pots_url = f"https://api.monzo.com/pots?current_account_id={account_id}"
            response = requests.get(pots_url, headers=headers, timeout=10)
            
            if response.status_code == 200:
                pots_data = response.json()
                for pot in pots_data.get("pots", []):
                    if pot.get("deleted", False):
                        continue
                        
                    pot_id = pot.get("id", "")
                    pot_name = pot.get("name", "Unknown")
                    pot_balance = pot.get("balance", 0) / 100.0
                    
                    if pot_id:
                        pot_list.append((str(pot_id), f"{pot_name} (£{pot_balance:.2f})"))
            else:
                error_msg = f"Error: {response.status_code}"
                if response.status_code == 403:
                    error_msg = "Error: Insufficient permissions"
                return [("none", error_msg)]
                
        except Exception as e:
            self.errorLog(f"Error fetching pot list: {str(e)}")
            return [("none", "Error fetching pots")]
            
        if len(pot_list) == 0:
            return [("none", "No active pots found")]
            
        return pot_list
    
    ########################################
    ########################################
    # Test Connection
    ########################################
    def _performConnectionTest(self, access_token, refresh_token, client_id, client_secret, label_for_log):
        """Run the actual /ping/whoami test. Returns (success: bool, message: str).
        
        On 401, attempts a single refresh-and-retry if refresh_token + client credentials
        are available. Logs progress to the Indigo Event Log under 'Monzo Bank'.
        
        label_for_log is just a string used in log messages (e.g. device name) so the
        user can tell which auth device the test relates to in the log.
        """
        if not access_token:
            indigo.server.log(f"✗ {label_for_log}: no Access Token provided", type="Monzo Bank", isError=True)
            return False, "No access token"
        
        whoami_url = "https://api.monzo.com/ping/whoami"
        
        try:
            indigo.server.log(f"Testing connection for {label_for_log}...", type="Monzo Bank")
            headers = {"Authorization": f"Bearer {access_token}"}
            response = requests.get(whoami_url, headers=headers, timeout=10)
            
            # 401 - try a refresh then retry once
            if response.status_code == 401:
                self.debugLog("/ping/whoami returned 401 - attempting refresh")
                if not all([refresh_token, client_id, client_secret]):
                    msg = "Access token rejected (401) and no refresh credentials available to recover"
                    indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
                    return False, msg
                
                # Manual refresh (don't use refreshAccessToken because we may not have
                # a saved auth device - the button case operates on unsaved form values)
                token_url = "https://api.monzo.com/oauth2/token"
                refresh_data = {
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token
                }
                refresh_response = requests.post(token_url, data=refresh_data, timeout=10)
                
                if refresh_response.status_code != 200:
                    msg = f"Access token rejected and refresh also failed ({refresh_response.status_code}). Re-run the OAuth helper."
                    indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
                    self.debugLog(f"Refresh response body: {refresh_response.text}")
                    return False, msg
                
                # Got fresh tokens - retry whoami
                token_data = refresh_response.json()
                new_access_token = token_data.get("access_token", "")
                indigo.server.log(f"  Tokens were stale - refreshed automatically", type="Monzo Bank")
                
                headers = {"Authorization": f"Bearer {new_access_token}"}
                response = requests.get(whoami_url, headers=headers, timeout=10)
            
            # 403 - user hasn't approved in app
            if response.status_code == 403:
                msg = "Authenticated but not approved. Open the Monzo mobile app and tap 'Approve' on the OAuth prompt, then test again."
                indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
                return False, msg
            
            if response.status_code != 200:
                msg = f"Unexpected response from Monzo: HTTP {response.status_code}"
                indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
                self.debugLog(f"Response body: {response.text}")
                return False, msg
            
            # 200 - parse and report
            data = response.json()
            authenticated = data.get("authenticated", False)
            user_id = data.get("user_id", "unknown")
            client_id_returned = data.get("client_id", "unknown")
            
            if authenticated:
                indigo.server.log(f"✓ {label_for_log}: connection OK", type="Monzo Bank")
                indigo.server.log(f"  user_id: {user_id}", type="Monzo Bank")
                indigo.server.log(f"  client_id: {client_id_returned}", type="Monzo Bank")
                return True, f"OK (user {user_id})"
            else:
                msg = "API returned authenticated=false (unexpected)"
                indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
                return False, msg
                
        except requests.exceptions.ConnectionError as e:
            msg = f"Network error: {str(e)}"
            indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
            return False, msg
        except requests.exceptions.Timeout:
            msg = "Request timed out talking to api.monzo.com"
            indigo.server.log(f"✗ {label_for_log}: {msg}", type="Monzo Bank", isError=True)
            return False, msg
        except Exception as e:
            self.errorLog(f"Exception during connection test: {str(e)}")
            return False, str(e)
    
    ########################################
    def buttonTestConnectionPressed(self, valuesDict, typeId, devId):
        """Button callback on the Auth device config dialog. Operates on the
        current (possibly unsaved) form values so the user can test pasted
        tokens before saving."""
        access_token = valuesDict.get("accessToken", "")
        refresh_token = valuesDict.get("refreshToken", "")
        client_id = valuesDict.get("clientId", "")
        client_secret = valuesDict.get("clientSecret", "")
        
        # Use device name if device already exists, else generic label
        label = "Auth device (unsaved)"
        if devId and devId != 0:
            try:
                label = indigo.devices[devId].name
            except Exception:
                pass
        
        self._performConnectionTest(access_token, refresh_token, client_id, client_secret, label)
        return valuesDict
    
    ########################################
    def menuRefreshAll(self):
        """Menu item: Plugins -> Monzo Bank -> Refresh All Data.
        
        Triggers an immediate balance + pots refresh on every Monzo Account
        and Pot device. Useful when you want to fetch the latest data
        without waiting for the next polling cycle. Logs progress to the
        Event Log so the user has visual confirmation it ran."""
        try:
            account_count = 0
            pot_count = 0
            errors = 0
            
            indigo.server.log("Refreshing all Monzo data...", type="Monzo Bank")
            
            for dev in indigo.devices.iter("self"):
                try:
                    if dev.deviceTypeId == "monzoAccountDevice" and dev.enabled:
                        self.updateAccountData(dev)
                        account_count += 1
                    elif dev.deviceTypeId == "monzoPotDevice" and dev.enabled:
                        self.updatePotData(dev)
                        pot_count += 1
                except Exception as e:
                    errors += 1
                    self.debugLog(f"menuRefreshAll: error refreshing {dev.name}: {str(e)}")
            
            if errors:
                indigo.server.log(f"Refresh complete: {account_count} accounts, {pot_count} pots, {errors} errors", type="Monzo Bank")
            else:
                indigo.server.log(f"Refresh complete: {account_count} accounts, {pot_count} pots", type="Monzo Bank")
        except Exception as e:
            self.errorLog(f"menuRefreshAll exception: {str(e)}")
        return True
    
    ########################################
    ########################################
    # Stale webhook cleanup
    ########################################
    def _cleanupStaleWebhooks(self, account_id, access_token, keep_id="", aggressive=False, label=""):
        """Fetch every webhook Monzo has registered for this account and remove
        stale ones, keeping keep_id (the current registration), if given.

        aggressive=False (automatic, on registration): only removes webhooks
            whose URL contains '/whk-' - this plugin's own secret-path
            signature - so another app's webhook on the same account is never
            touched. Catches every stray left by v2.4.5 onwards.
        aggressive=True (Clean Up Webhooks menu item, user-initiated): removes
            everything except keep_id, including pre-v2.4.5 registrations that
            have no '/whk-' path.

        Returns (removed, failed)."""
        headers = {"Authorization": f"Bearer {access_token}"}
        resp = requests.get("https://api.monzo.com/webhooks", headers=headers,
                            params={"account_id": account_id}, timeout=15)
        if resp.status_code != 200:
            self.debugLog(f"Webhook list for {account_id}: HTTP {resp.status_code}")
            return (0, 0)
        hooks = resp.json().get("webhooks", []) or []

        removed = failed = 0
        for h in hooks:
            hid = h.get("id", "")
            url = h.get("url", "") or ""
            if not hid or hid == keep_id:
                continue
            if not aggressive and "/whk-" not in url:
                continue
            try:
                d = requests.delete(f"https://api.monzo.com/webhooks/{hid}", headers=headers, timeout=15)
                if d.status_code in (200, 204, 404):
                    removed += 1
                    self.debugLog(f"Removed stale webhook {hid} ({url}) for {account_id}")
                else:
                    failed += 1
                    self.debugLog(f"Could not remove webhook {hid}: HTTP {d.status_code}")
            except Exception as e:
                failed += 1
                self.debugLog(f"Could not remove webhook {hid}: {e}")
            time.sleep(0.3)  # gentle on Monzo's rate limiter

        if removed or failed:
            msg = f"Removed {removed} stale webhook(s) for {label or account_id}"
            if failed:
                msg += f" ({failed} could not be removed - see debug log)"
            indigo.server.log(msg, type="Monzo Bank", isError=bool(failed))
        return (removed, failed)

    ########################################
    def menuCleanUpWebhooks(self, valuesDict, typeId):
        """Menu item: Plugins -> Monzo Bank -> Clean Up Webhooks...
        Removes every webhook Monzo has registered for each Monzo account,
        except the plugin's current one. Runs in the background so the
        dialog closes straight away; progress goes to the Event Log."""
        threading.Thread(target=self._cleanUpAllWebhooks, daemon=True).start()
        return True

    def _cleanUpAllWebhooks(self):
        indigo.server.log("Cleaning up Monzo webhooks...", type="Monzo Bank")
        current_url = self._fullWebhookUrl() if self.useWebhooks else ""
        total_removed = total_failed = 0
        for dev in indigo.devices.iter("self.monzoAccountDevice"):
            account_id = dev.pluginProps.get("accountId", "")
            auth_id = dev.pluginProps.get("authDevice", "")
            if not account_id or not auth_id:
                continue
            try:
                auth_dev = indigo.devices[int(auth_id)]
                token = self.getValidAccessToken(auth_dev)
                if not token:
                    indigo.server.log(f"  {dev.name}: no valid access token - skipped", type="Monzo Bank", isError=True)
                    continue
                # Work out which registration to keep: the plugin's own
                # current one, provided it points at the current URL.
                keep_id = ""
                if current_url:
                    resp = requests.get("https://api.monzo.com/webhooks",
                                        headers={"Authorization": f"Bearer {token}"},
                                        params={"account_id": account_id}, timeout=15)
                    if resp.status_code == 200:
                        hooks = resp.json().get("webhooks", []) or []
                        persisted = dev.pluginProps.get("registeredWebhookId", "")
                        matching = [h["id"] for h in hooks if h.get("url") == current_url]
                        keep_id = persisted if persisted in matching else (matching[0] if matching else "")
                removed, failed = self._cleanupStaleWebhooks(account_id, token, keep_id=keep_id,
                                                             aggressive=True, label=dev.name)
                total_removed += removed
                total_failed += failed
                if not keep_id and dev.pluginProps.get("registeredWebhookId", ""):
                    # Nothing kept (webhooks off, or current one missing) -
                    # forget the stored ID so it isn't reused.
                    props = dev.pluginProps
                    props["registeredWebhookId"] = ""
                    dev.replacePluginPropsOnServer(props)
                    self.registered_webhooks.pop(account_id, None)
            except Exception as e:
                total_failed += 1
                indigo.server.log(f"  {dev.name}: cleanup failed - {e}", type="Monzo Bank", isError=True)
        summary = f"Webhook cleanup complete: {total_removed} removed"
        if total_failed:
            summary += f", {total_failed} failed"
        if not current_url:
            summary += " (webhooks are off, so none were kept)"
        indigo.server.log(summary, type="Monzo Bank", isError=bool(total_failed))

    def menuTestConnection(self, valuesDict, typeId):
        """Menu item callback under Plugins -> Monzo Bank -> Test Connection.
        Reads tokens from the selected (saved) Auth device."""
        auth_device_id = valuesDict.get("authDevice", "")
        if not auth_device_id or auth_device_id == "":
            indigo.server.log("Please select an Auth Device", type="Monzo Bank", isError=True)
            return False, valuesDict
        
        try:
            auth_dev = indigo.devices[int(auth_device_id)]
        except Exception:
            indigo.server.log("Invalid auth device selected", type="Monzo Bank", isError=True)
            return False, valuesDict
        
        access_token = auth_dev.pluginProps.get("accessToken", "")
        refresh_token = auth_dev.pluginProps.get("refreshToken", "")
        client_id = auth_dev.pluginProps.get("clientId", "")
        client_secret = auth_dev.pluginProps.get("clientSecret", "")
        
        self._performConnectionTest(access_token, refresh_token, client_id, client_secret, auth_dev.name)
        return True, valuesDict
    
    ########################################
    def buttonRefreshAccountsPressed(self, valuesDict, typeId, devId):
        """Button callback to refresh account list"""
        if not valuesDict.get("authDevice") or valuesDict.get("authDevice") == "":
            indigo.server.log("Please select an Auth Device before loading accounts.", type="Monzo Bank")
            return valuesDict
        
        try:
            auth_device_id = valuesDict.get("authDevice")
            auth_dev = indigo.devices[int(auth_device_id)]
            access_token = auth_dev.pluginProps.get("accessToken", None)
            
            if not access_token:
                indigo.server.log("The selected Auth Device doesn't have an access token.", type="Monzo Bank", isError=True)
                return valuesDict
            
            headers = {"Authorization": f"Bearer {access_token}"}
            response = requests.get("https://api.monzo.com/accounts", headers=headers, timeout=10)
            
            if response.status_code == 200:
                accounts_data = response.json()
                account_count = len([a for a in accounts_data.get("accounts", []) if not a.get("closed", False)])
                
                if account_count > 0:
                    indigo.server.log(f"Successfully loaded {account_count} account(s). Please select an account from the dropdown.", type="Monzo Bank")
                else:
                    indigo.server.log("No active accounts found.", type="Monzo Bank", isError=True)
                    
            elif response.status_code == 403:
                indigo.server.log("Access forbidden (403). Please approve the app in your Monzo mobile app.", type="Monzo Bank", isError=True)
            else:
                indigo.server.log(f"Error loading accounts: HTTP {response.status_code}", type="Monzo Bank", isError=True)
                
        except Exception as e:
            self.errorLog(f"Error in buttonRefreshAccountsPressed: {str(e)}")
            indigo.server.log(f"Error loading accounts: {str(e)}", type="Monzo Bank", isError=True)
        
        return valuesDict
    
    ########################################
    def buttonRefreshPotsPressed(self, valuesDict, typeId, devId):
        """Button callback to refresh pot list"""
        if not valuesDict.get("accountDevice") or valuesDict.get("accountDevice") == "":
            indigo.server.log("Please select an Account Device before loading pots.", type="Monzo Bank")
            return valuesDict
        
        try:
            account_device_id = valuesDict.get("accountDevice")
            account_dev = indigo.devices[int(account_device_id)]
            
            auth_device_id = account_dev.pluginProps.get("authDevice", None)
            if not auth_device_id:
                indigo.server.log("The selected Account Device has no auth device configured.", type="Monzo Bank", isError=True)
                return valuesDict
                
            auth_dev = indigo.devices[int(auth_device_id)]
            access_token = auth_dev.pluginProps.get("accessToken", None)
            
            if not access_token:
                indigo.server.log("No access token available.", type="Monzo Bank", isError=True)
                return valuesDict
            
            account_id = account_dev.pluginProps.get("accountId", None)
            if not account_id or account_id == "none":
                indigo.server.log("The selected Account Device has no account selected.", type="Monzo Bank", isError=True)
                return valuesDict
            
            headers = {"Authorization": f"Bearer {access_token}"}
            pots_url = f"https://api.monzo.com/pots?current_account_id={account_id}"
            response = requests.get(pots_url, headers=headers, timeout=10)
            
            if response.status_code == 200:
                pots_data = response.json()
                pots = pots_data.get("pots", [])
                pot_count = len([p for p in pots if not p.get("deleted", False)])
                
                if pot_count > 0:
                    indigo.server.log(f"Successfully loaded {pot_count} pot(s). Please select a pot from the dropdown.", type="Monzo Bank")
                else:
                    indigo.server.log("No active pots found for this account.", type="Monzo Bank", isError=True)
                    
            elif response.status_code == 403:
                indigo.server.log("Access forbidden (403). Please approve the app in your Monzo mobile app.", type="Monzo Bank", isError=True)
            else:
                indigo.server.log(f"Error loading pots: HTTP {response.status_code}", type="Monzo Bank", isError=True)
                
        except Exception as e:
            self.errorLog(f"Error in buttonRefreshPotsPressed: {str(e)}")
            indigo.server.log(f"Error loading pots: {str(e)}", type="Monzo Bank", isError=True)
        
        return valuesDict
        
    ########################################
    ########################################
    # Auto-Create Devices
    ########################################
    def _friendlyAccountType(self, account):
        """Map Monzo's account_type to a friendly label (matches getAccountList).
        Falls back to the account's description or a title-cased version of the type."""
        account_type = account.get("type", "")
        if account_type == "uk_retail":
            return "Current Account"
        elif account_type == "uk_retail_joint":
            return "Joint Account"
        elif account_type == "uk_monzo_flex":
            return "Monzo Flex"
        elif account_type == "uk_monzo_flex_backing_loan":
            return "Flex Credit"
        elif account_type == "uk_business":
            return "Business Account"
        elif "reward" in account_type.lower():
            return "Rewards"
        else:
            return account.get("description") or account_type.replace("_", " ").title()
    
    ########################################
    def _lastFour(self, account):
        """Last 4 digits of account_number, or '' if not present (Flex/Rewards)."""
        account_number = account.get("account_number", "") or ""
        if account_number and len(account_number) >= 4:
            return account_number[-4:]
        return ""
    
    ########################################
    def _renderTemplate(self, template, account, pot=None):
        """Substitute tokens in a name template. Pure literal substitution -
        empty tokens stay empty (e.g. '<Last 4>' for Flex becomes '').
        
        Tokens:
          <Account Type>  e.g. 'Current Account', 'Joint Account', 'Monzo Flex'
          <Last 4>        last 4 digits of account_number, or empty
          <Account ID>    raw 'acc_...' identifier
          <Pot Name>      pot's name from Monzo (only when pot is not None)
        """
        if not template:
            template = ""
        result = template
        result = result.replace("<Account Type>", self._friendlyAccountType(account))
        result = result.replace("<Last 4>", self._lastFour(account))
        result = result.replace("<Account ID>", account.get("id", ""))
        if pot is not None:
            result = result.replace("<Pot Name>", pot.get("name", "") or "")
        else:
            # Strip the pot token if no pot context (used for account templates)
            result = result.replace("<Pot Name>", "")
        return result.strip()
    
    ########################################
    def _findExistingAccountDevice(self, account_id):
        """Return the existing Indigo device for this Monzo account_id, or None."""
        for dev in indigo.devices.iter("self.monzoAccountDevice"):
            if dev.pluginProps.get("accountId", "") == account_id:
                return dev
        return None
    
    ########################################
    def _findExistingPotDevice(self, pot_id):
        """Return the existing Indigo device for this Monzo pot_id, or None."""
        for dev in indigo.devices.iter("self.monzoPotDevice"):
            if dev.pluginProps.get("potId", "") == pot_id:
                return dev
        return None
    
    ########################################
    def _fetchAccountsForAuth(self, access_token):
        """Hit Monzo /accounts and return (success, accounts_list_or_error_msg)."""
        try:
            headers = {"Authorization": f"Bearer {access_token}"}
            response = requests.get("https://api.monzo.com/accounts", headers=headers, timeout=10)
            if response.status_code == 200:
                return True, response.json().get("accounts", [])
            elif response.status_code == 403:
                return False, "403 - open the Monzo mobile app and tap 'Approve' on the OAuth prompt"
            else:
                return False, f"HTTP {response.status_code}"
        except Exception as e:
            return False, str(e)
    
    ########################################
    def _fetchPotsForAccount(self, access_token, account_id):
        """Hit Monzo /pots for the given account, return (success, pots_or_error)."""
        try:
            headers = {"Authorization": f"Bearer {access_token}"}
            url = f"https://api.monzo.com/pots?current_account_id={account_id}"
            response = requests.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                return True, response.json().get("pots", [])
            elif response.status_code == 403:
                return False, "403 - open the Monzo mobile app and tap 'Approve' on the OAuth prompt"
            else:
                return False, f"HTTP {response.status_code}"
        except Exception as e:
            return False, str(e)
    
    ########################################
    def _createAccountDevice(self, account, template, folder_id, auth_dev_id):
        """Create one Account device for the given Monzo account. Returns
        (status, message) where status is 'created', 'skipped', or 'error'."""
        account_id = account.get("id", "")
        if not account_id:
            return ("error", "account has no id")
        
        existing = self._findExistingAccountDevice(account_id)
        if existing:
            return ("skipped", f"already exists as '{existing.name}'")
        
        name = self._renderTemplate(template, account)
        if not name:
            name = f"Monzo Account {account_id}"
        
        # Make name unique within Indigo (device names must be unique globally)
        original_name = name
        suffix = 2
        while name in indigo.devices:
            name = f"{original_name} ({suffix})"
            suffix += 1
        
        try:
            new_dev = indigo.device.create(
                protocol=indigo.kProtocol.Plugin,
                address=account_id,
                name=name,
                description=f"Monzo {self._friendlyAccountType(account)}",
                pluginId=self.pluginId,
                deviceTypeId="monzoAccountDevice",
                folder=folder_id,
                props={
                    "authDevice": str(auth_dev_id),
                    "accountId": account_id,
                },
            )
            return ("created", f"created '{new_dev.name}'")
        except Exception as e:
            return ("error", f"create failed: {str(e)}")
    
    ########################################
    def _createPotDevice(self, pot, account, account_dev_id, template, folder_id):
        """Create one Pot device. Returns (status, message)."""
        pot_id = pot.get("id", "")
        if not pot_id:
            return ("error", "pot has no id")
        
        if pot.get("deleted", False):
            return ("skipped", "pot is deleted")
        
        existing = self._findExistingPotDevice(pot_id)
        if existing:
            return ("skipped", f"already exists as '{existing.name}'")
        
        name = self._renderTemplate(template, account, pot=pot)
        if not name:
            name = f"Monzo Pot {pot_id}"
        
        original_name = name
        suffix = 2
        while name in indigo.devices:
            name = f"{original_name} ({suffix})"
            suffix += 1
        
        try:
            new_dev = indigo.device.create(
                protocol=indigo.kProtocol.Plugin,
                address=pot_id,
                name=name,
                description=f"Monzo Pot - {pot.get('name', '')}",
                pluginId=self.pluginId,
                deviceTypeId="monzoPotDevice",
                folder=folder_id,
                props={
                    "accountDevice": str(account_dev_id),
                    "potId": pot_id,
                },
            )
            return ("created", f"created '{new_dev.name}'")
        except Exception as e:
            return ("error", f"create failed: {str(e)}")
    
    ########################################
    def _autoCreateAccountsCore(self, auth_dev, access_token, account_template, also_create_pots, pot_template):
        """Shared body for the two Auth-device buttons.
        
        auth_dev: the saved Indigo device (used for folder placement and id linking).
        access_token: an already-resolved access token. The caller picks between
            the unsaved form values (so a fresh setup can auto-create before
            the device has been saved for the first time) or the saved props.
        """
        if not access_token:
            indigo.server.log("Auto-create: no valid access token - paste tokens into the form, then click again", type="Monzo Bank", isError=True)
            return
        
        success, result = self._fetchAccountsForAuth(access_token)
        if not success:
            indigo.server.log(f"Auto-create: failed to fetch accounts ({result})", type="Monzo Bank", isError=True)
            return
        
        accounts = result
        # Filter out closed accounts (we don't want to create devices for them)
        accounts = [a for a in accounts if not a.get("closed", False)]
        
        folder_id = auth_dev.folderId  # 0 = no folder = root
        
        indigo.server.log(f"Auto-create: found {len(accounts)} active account(s)", type="Monzo Bank")
        
        created_accounts = 0
        skipped_accounts = 0
        error_accounts = 0
        created_pots = 0
        skipped_pots = 0
        error_pots = 0
        
        for account in accounts:
            status, msg = self._createAccountDevice(account, account_template, folder_id, auth_dev.id)
            label = self._friendlyAccountType(account)
            if status == "created":
                created_accounts += 1
                indigo.server.log(f"  ✓ {label}: {msg}", type="Monzo Bank")
            elif status == "skipped":
                skipped_accounts += 1
                indigo.server.log(f"  ↷ {label}: {msg}", type="Monzo Bank")
            else:
                error_accounts += 1
                indigo.server.log(f"  ✗ {label}: {msg}", type="Monzo Bank", isError=True)
            
            if also_create_pots:
                # Whether the account device was just created or already existed,
                # we need a reference to it so we can link pots to it.
                account_dev = self._findExistingAccountDevice(account.get("id", ""))
                if not account_dev:
                    indigo.server.log(f"    (couldn't find account device to link pots to)", type="Monzo Bank", isError=True)
                    continue
                
                ok, pots_or_err = self._fetchPotsForAccount(access_token, account.get("id", ""))
                if not ok:
                    indigo.server.log(f"    couldn't fetch pots for {label}: {pots_or_err}", type="Monzo Bank", isError=True)
                    continue
                
                pots = [p for p in pots_or_err if not p.get("deleted", False)]
                if not pots:
                    self.debugLog(f"    no active pots for {label}")
                    continue
                
                for pot in pots:
                    pot_status, pot_msg = self._createPotDevice(pot, account, account_dev.id, pot_template, folder_id)
                    pot_label = pot.get("name", "?")
                    if pot_status == "created":
                        created_pots += 1
                        indigo.server.log(f"    ✓ Pot '{pot_label}': {pot_msg}", type="Monzo Bank")
                    elif pot_status == "skipped":
                        skipped_pots += 1
                        indigo.server.log(f"    ↷ Pot '{pot_label}': {pot_msg}", type="Monzo Bank")
                    else:
                        error_pots += 1
                        indigo.server.log(f"    ✗ Pot '{pot_label}': {pot_msg}", type="Monzo Bank", isError=True)
        
        # Summary
        if also_create_pots:
            indigo.server.log(
                f"Auto-create complete: accounts created={created_accounts} skipped={skipped_accounts} errors={error_accounts}; "
                f"pots created={created_pots} skipped={skipped_pots} errors={error_pots}",
                type="Monzo Bank")
        else:
            indigo.server.log(
                f"Auto-create complete: created={created_accounts} skipped={skipped_accounts} errors={error_accounts}",
                type="Monzo Bank")
    
    ########################################
    def buttonAutoCreateAccountsPressed(self, valuesDict, typeId, devId):
        """Auth device button: create one Indigo Account device per Monzo account.
        
        Uses access token from the current form values if present (so a freshly
        configured Auth device can auto-create before being saved permanently).
        Falls back to the saved values otherwise.
        """
        if not devId or devId == 0:
            indigo.server.log("Click Save to create the Auth device first, then re-open it and click Auto-Create.", type="Monzo Bank", isError=True)
            return valuesDict
        
        try:
            auth_dev = indigo.devices[devId]
        except Exception:
            indigo.server.log("Could not find the Auth device.", type="Monzo Bank", isError=True)
            return valuesDict
        
        # Prefer the form's current values - this lets the user paste fresh
        # tokens, click Auto-Create, and have it work without a save round-trip.
        access_token = valuesDict.get("accessToken", "") or self.getValidAccessToken(auth_dev)
        
        account_template = valuesDict.get("accountNameTemplate", "Monzo - <Account Type>")
        self._autoCreateAccountsCore(auth_dev, access_token, account_template, also_create_pots=False, pot_template="")
        return valuesDict
    
    ########################################
    def buttonAutoCreateAllPressed(self, valuesDict, typeId, devId):
        """Auth device button: create accounts AND all their pots."""
        if not devId or devId == 0:
            indigo.server.log("Click Save to create the Auth device first, then re-open it and click Auto-Create.", type="Monzo Bank", isError=True)
            return valuesDict
        
        try:
            auth_dev = indigo.devices[devId]
        except Exception:
            indigo.server.log("Could not find the Auth device.", type="Monzo Bank", isError=True)
            return valuesDict
        
        access_token = valuesDict.get("accessToken", "") or self.getValidAccessToken(auth_dev)
        
        account_template = valuesDict.get("accountNameTemplate", "Monzo - <Account Type>")
        pot_template = valuesDict.get("potNameTemplate", "Monzo - <Account Type> - <Pot Name>")
        self._autoCreateAccountsCore(auth_dev, access_token, account_template, also_create_pots=True, pot_template=pot_template)
        return valuesDict
    
    ########################################
    def buttonAutoCreatePotsPressed(self, valuesDict, typeId, devId):
        """Account device button: create one Indigo Pot device per Monzo pot
        in this account. Reads the pot template from the linked Auth device."""
        if not devId or devId == 0:
            indigo.server.log("Please save the Account device before auto-creating pots.", type="Monzo Bank", isError=True)
            return valuesDict
        
        try:
            account_dev = indigo.devices[devId]
        except Exception:
            indigo.server.log("Could not find the Account device.", type="Monzo Bank", isError=True)
            return valuesDict
        
        auth_device_id = valuesDict.get("authDevice", "") or account_dev.pluginProps.get("authDevice", "")
        account_id = valuesDict.get("accountId", "") or account_dev.pluginProps.get("accountId", "")
        
        if not auth_device_id:
            indigo.server.log("This Account device has no Auth Device selected.", type="Monzo Bank", isError=True)
            return valuesDict
        if not account_id or account_id == "none":
            indigo.server.log("This Account device has no Monzo account selected.", type="Monzo Bank", isError=True)
            return valuesDict
        
        try:
            auth_dev = indigo.devices[int(auth_device_id)]
        except Exception:
            indigo.server.log("Could not find the linked Auth device.", type="Monzo Bank", isError=True)
            return valuesDict
        
        access_token = self.getValidAccessToken(auth_dev)
        if not access_token:
            indigo.server.log("Auto-create pots: no valid access token from Auth device.", type="Monzo Bank", isError=True)
            return valuesDict
        
        # We need the full account object (not just the id) so the pot template
        # can use <Account Type> etc. Fetch /accounts and find the matching one.
        ok, accounts_or_err = self._fetchAccountsForAuth(access_token)
        if not ok:
            indigo.server.log(f"Auto-create pots: failed to fetch accounts ({accounts_or_err})", type="Monzo Bank", isError=True)
            return valuesDict
        
        account = next((a for a in accounts_or_err if a.get("id") == account_id), None)
        if not account:
            indigo.server.log(f"Auto-create pots: account {account_id} not found in API response.", type="Monzo Bank", isError=True)
            return valuesDict
        
        # Read pot template from the linked Auth device
        pot_template = auth_dev.pluginProps.get("potNameTemplate", "Monzo - <Account Type> - <Pot Name>")
        
        ok, pots_or_err = self._fetchPotsForAccount(access_token, account_id)
        if not ok:
            indigo.server.log(f"Auto-create pots: failed to fetch pots ({pots_or_err})", type="Monzo Bank", isError=True)
            return valuesDict
        
        pots = [p for p in pots_or_err if not p.get("deleted", False)]
        if not pots:
            indigo.server.log(f"Auto-create pots: no active pots found for {account_dev.name}", type="Monzo Bank")
            return valuesDict
        
        folder_id = account_dev.folderId
        created = skipped = errors = 0
        indigo.server.log(f"Auto-create pots for {account_dev.name}: {len(pots)} active pot(s) found", type="Monzo Bank")
        
        for pot in pots:
            status, msg = self._createPotDevice(pot, account, account_dev.id, pot_template, folder_id)
            pot_label = pot.get("name", "?")
            if status == "created":
                created += 1
                indigo.server.log(f"  ✓ Pot '{pot_label}': {msg}", type="Monzo Bank")
            elif status == "skipped":
                skipped += 1
                indigo.server.log(f"  ↷ Pot '{pot_label}': {msg}", type="Monzo Bank")
            else:
                errors += 1
                indigo.server.log(f"  ✗ Pot '{pot_label}': {msg}", type="Monzo Bank", isError=True)
        
        indigo.server.log(f"Auto-create pots complete: created={created} skipped={skipped} errors={errors}", type="Monzo Bank")
        return valuesDict
    
    ########################################
    def getPrefsConfigUiValues(self):
        """Populate the plugin config dialog when it opens. We use this to
        write the computed full webhook URL (base + path secret) into the
        read-only display field, since it isn't a real persisted pref - it's
        derived from webhookUrl + webhookPathSecret each time."""
        valuesDict = super(Plugin, self).getPrefsConfigUiValues()[0]
        # Show the full URL the plugin will register with Monzo
        valuesDict["webhookFullUrlDisplay"] = self._fullWebhookUrl() or "(set Public Webhook URL above and save)"
        # Make sure the hidden secret is in the dialog values so it's preserved
        # on save (otherwise blank-field behaviour might wipe it).
        valuesDict["webhookPathSecret"] = self.webhookPathSecret
        return (valuesDict, indigo.Dict())
    
    ########################################
    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        """Called when plugin config dialog is closed"""
        if not userCancelled:
            self.debug = valuesDict.get("showDebugInfo", False)
            old_show_balance = self.showBalanceInState
            self.showBalanceInState = valuesDict.get("showBalanceInState", True)
            self.updateFrequency = float(valuesDict.get("updateFrequency", 60))
            old_webhook_setting = self.useWebhooks
            old_webhook_url = self._fullWebhookUrl()
            self.useWebhooks = valuesDict.get("useWebhooks", False)
            self.webhookPort = int(valuesDict.get("webhookPort", 8765))
            self.webhookUrl = valuesDict.get("webhookUrl", "")
            
            # Preserve the path secret. Regenerate only if genuinely missing -
            # never overwrite an existing one, since that would invalidate every
            # webhook URL already registered with Monzo.
            posted_secret = valuesDict.get("webhookPathSecret", "") or ""
            if posted_secret:
                self.webhookPathSecret = posted_secret
            elif not self.webhookPathSecret:
                self.webhookPathSecret = secrets.token_urlsafe(18)
            self.pluginPrefs["webhookPathSecret"] = self.webhookPathSecret
            
            new_webhook_url = self._fullWebhookUrl()
            
            # Start/stop the local HTTP server if the on/off setting changed
            if old_webhook_setting != self.useWebhooks:
                if self.useWebhooks:
                    self.startWebhookServer()
                else:
                    self.stopWebhookServer()
            
            # If webhooks are on and the public URL (or secret) changed,
            # re-register every known Account device with Monzo immediately,
            # rather than waiting for a restart. A short stagger between each
            # avoids firing a burst of near-simultaneous requests at Monzo.
            if self.useWebhooks and new_webhook_url and old_webhook_url != new_webhook_url:
                indigo.server.log("Webhook URL changed - re-registering with Monzo", type="Monzo Bank")
                self.registered_webhooks = {}
                for i, d in enumerate(indigo.devices.iter("self.monzoAccountDevice")):
                    try:
                        account_id = d.pluginProps.get("accountId", "")
                        auth_device_id = d.pluginProps.get("authDevice", "")
                        if account_id and auth_device_id:
                            if i > 0:
                                time.sleep(1.5)
                            auth_dev = indigo.devices[int(auth_device_id)]
                            self.registerWebhook(account_id, auth_dev)
                    except Exception as e:
                        self.debugLog(f"Re-register failed for {d.name}: {str(e)}")
            
            # If the show-balance toggle changed, refresh all devices so the
            # State column updates immediately rather than waiting for the next poll.
            if old_show_balance != self.showBalanceInState:
                self.debugLog("Balance display preference changed - refreshing all devices")
                for devId, dev_info in list(self.device_dict.items()):
                    dev = dev_info['device']
                    try:
                        if dev.deviceTypeId == "monzoAccountDevice":
                            self.updateAccountData(dev)
                        elif dev.deviceTypeId == "monzoPotDevice":
                            self.updatePotData(dev)
                    except Exception as e:
                        self.debugLog(f"Error refreshing {dev.name}: {str(e)}")
