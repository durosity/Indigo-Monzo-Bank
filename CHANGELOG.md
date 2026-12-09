# Changelog

## [2.10.2] - 2026-12-09

### Fixed
- **Attachments failed with "400 Bad Request" for files with spaces in their name** (e.g. `AA Invoice 09-12-2026 - 4663791 - 943.50.pdf`). Monzo's attachment API rejects spaces in file names ("Invalid characters in file name"). The name sent to Monzo now has spaces and other unsupported characters replaced with `-` (e.g. `AA-Invoice-09-12-2026-4663791-943.50.pdf`); the local file keeps its name.
- Attachment errors now include Monzo's own error message rather than a bare HTTP status.

## [2.10.1] - 2026-12-09

### Fixed
- **Attach PDF From Folder failed with "invalid Amount '%%t:amount%%'" when run from a Transaction Matches trigger.** Its Transaction ID and Amount fields defaulted to `%%t:transactionId%%` / `%%t:amount%%`, but in Indigo `%%t:…%%` is the *time* substitution, not trigger data, so they never resolved. The action now reads the matched transaction from the `event_data` Indigo passes to actions run by a trigger. Leave both fields blank to use the transaction that fired the trigger; existing actions still holding the old `%%t:` defaults are handled automatically and don't need editing.
- Help text and README now describe `%%e:"transactionId"%%`, `%%e:"amount"%%` and `%%e:"description"%%` for using the match in other actions.

## [2.10.0] - 2026-12-03

### Fixed
- **Duplicate webhook registrations.** Previous versions registered a new webhook with Monzo on every restart or webhook URL change without removing the old one, because the only record of what was registered lived in memory and was lost on restart. Accounts could build up dozens of stale registrations, which can stop Monzo delivering webhooks at all. The plugin now persists each account's webhook ID on the Account device (`registeredWebhookId`, hidden) and deletes its previous registration before creating a new one, so there is only ever one webhook per account.
- Changes to that internal `registeredWebhookId` prop don't trigger a device restart (`didDeviceCommPropertyChange()`); any other props change still restarts the device as before.

### Added
- **Automatic stale-webhook cleanup.** After registering an account's webhook, the plugin fetches every webhook Monzo has on that account and removes stale ones left by older versions. It only removes webhooks carrying this plugin's own `/whk-` secret-path signature, so other apps' webhooks are never touched. Logs one line per account when anything is removed.
- **Plugins → Monzo Bank → Clean Up Webhooks…** for a thorough, user-initiated cleanup: removes every webhook on each Monzo account except the plugin's current one, including pre-2.4.5 registrations without a `/whk-` path. The dialog warns that this also removes other apps' webhooks. Runs in the background with progress in the Event Log. If webhooks are off, it removes them all and forgets the stored IDs. Deletes are paced ~0.3s apart for Monzo's rate limiter.
- **Duplicate-upload protection.** Every file attached to a transaction is recorded in a persistent ledger keyed by its SHA-256 content hash, so a renamed or copied file is still recognised. Both attach actions check the ledger and skip anything already attached, logging when they do. Stored in plugin prefs (`attachedFilesLedger`), saved after each attachment, capped at the most recent 1,000 entries.

### Changed
- **Attach PDF From Folder no longer deletes the file by default.** New "Delete file after upload" tickbox, unticked by default; when ticked, the file is deleted only after a successful upload.
- Attach PDF From Folder skips already-attached files and, if several unattached files share the amount, takes the newest by modification time (previously alphabetical, which with DD-MM-YYYY filenames isn't date order).

## [2.9.0] - 2026-11-26

### Fixed
- **CFBundleIdentifier regression**: had reverted to `com.indigoplugin.monzobank` on this branch; corrected back to `com.durosity.indigoplugin.monzobank`.

### Changed
- **Webhooks re-enabled** (opt-in, default off). v2.4.9 disabled webhooks entirely after direct port-forwarding proved unreliable (an IPv6 routing mismatch meant Monzo's webhook POSTs often weren't reaching the plugin) combined with a since-fixed bug where an expired access token at startup could trigger a burst of failed registrations and trip Monzo's Cloudflare rate limiter. The token-refresh bug was already fixed on this branch; this release restores the webhook mechanism and documents a tunnel-based setup (Cloudflare Tunnel / Tailscale Funnel) as the recommended delivery path instead of direct port forwarding, sidestepping the IPv6 issue entirely since the tunnel makes only an outbound connection.
- **"Log transactions to Event Log" toggles** (Account and Pot devices) and the **"Transaction Matches" trigger** are un-hidden/documented as requiring webhooks to actually work. Confirmed via direct testing against the live Monzo API that polling `/transactions` cannot see genuinely new transactions once past the first few minutes after OAuth - only transactions from the historical window at the time of last re-auth are ever returned, regardless of how long polling continues afterwards. This was previously suspected but not re-confirmed on this branch; the new franchise-invoice features (Transaction Matches trigger, Attach PDF From Folder) would not have worked as intended without webhooks actually delivering.
- Plugin preferences UI for webhooks (Use Webhooks, Public Webhook URL, Webhook Port, Full webhook URL display, setup instructions) un-hidden and setup instructions rewritten around the tunnel approach.
- Small startup stagger (minimum 1 second between registration attempts) added when multiple Account devices register webhooks at plugin start, as defence-in-depth against ever repeating the rate-limit incident, even though the root cause is already fixed.
- Restored "webhook URL changed → re-register immediately" behaviour on plugin preferences save (was removed when webhooks were hard-disabled in v2.4.9), now with the same startup stagger applied between devices.

### Notes
- Webhooks remain opt-in and default off: most installs won't have a tunnel set up, and balance display works fine on polling alone. Transaction-level features (Log Transactions, Transaction Matches) are the only things that actually need webhooks.

## [2.8.0] - 2026-11-26

### Fixed
- **Attach PDF From Folder...**: the Transaction ID and Amount fields' `%%t:...%%` defaults were never actually being expanded - a real bug caught before it shipped further. Both are now explicitly passed through `self.substitute()`, matching the pattern the older "Attach File To Matching Transaction..." action already used correctly.
- File-matching updated for the new AA Instructor filename convention ("AA Invoice DD-MM-YYYY - INVOICENUMBER - AMOUNT.pdf") - now reads the amount from the last " - "-separated segment before the extension, generically, rather than assuming an underscore-prefixed format or any specific extension.

### Added
- **Transaction Matches...** trigger's Amount and Name Contains fields now also support `%%v:variableId%%` / `%%d:deviceId:stateId%%` substitution, expanded via `self.substitute()` at match time - lets Amount track a variable something else keeps updated (e.g. AA Instructor's own weekly invoice-amount variable) instead of needing retyping into the trigger by hand every week. A reference to a variable that no longer exists is handled safely - that one trigger is skipped, without affecting any others.

## [2.7.0] - 2026-11-26

### Added
- New **Transaction Matches...** trigger (Events.xml): fires whenever a new transaction on a selected Monzo Account device matches a configured Amount and/or Name Contains (at least one must be set, or it never fires). The matched transaction's id, amount and merchant name/description are passed as trigger data, available to that trigger's own Action Group via `%%t:transactionId%%` / `%%t:amount%%` / `%%t:description%%`.
- New **Attach PDF From Folder...** action: designed to sit right after a Transaction Matches trigger in the same Action Group - its Transaction ID and Amount fields default to that trigger's own match via the substitution above, so normally only the folder path needs setting. Finds the file in that folder whose name starts with the matching amount (e.g. `943.50_4663791.pdf`), uploads and attaches it, then deletes the file so it's never reused.

### Removed
- The 2.6.0 "Auto-Attach Pending File" device option (and its four hand-off variables) - replaced entirely by the Trigger/Action pair above, which uses Indigo's own native automation primitives instead of a custom variable-watching mechanism.

### Why
Requested as a simpler, more "Indigo-native" way to wire this up than the previous variable-based design - a trigger with its own match criteria, and an action that reacts to it, is how Indigo users already think about automation.

## [2.6.0] - 2026-11-26

### Added
- New **Auto-Attach Pending File** option (on a Monzo Account device): watches every new transaction on that account (both the webhook and polling paths) and, the moment one matches the amount (and, optionally, a name substring) held in a pair of configured variables, automatically uploads and attaches the file at a configured File Path variable to it - then clears that variable so the same pending file is never matched twice. An optional Pending Since variable + expiry (default 21 days) clears a pending file that's gone unmatched too long, rather than risk it later attaching to an unrelated transaction of the same value.
- Entirely generic, same as 2.5.0's manual action: this feature has no knowledge of what's actually pending or why, or which other plugin (if any) set the variables - it only ever reacts to their current values. The existing **Attach File To Matching Transaction...** action is unchanged and still available for a one-off, manually-triggered attach within a specific date range.

### Why
Built for the same weekly-invoice use case as 2.5.0, but simplified: rather than a manually-triggered search within a guessed date window, the plugin now just watches continuously until the matching payment actually arrives - which naturally handles it landing a few days late (bank holidays, Christmas, etc.) with no date window to guess at all.

## [2.5.1] - 2026-11-26

### Fixed
- **Attach File To Matching Transaction...** now also accepts PDF, not just png/jpg/jpeg. 2.5.0's PDF rejection was based on a community report that turned out to be roughly 7 years old; checking again turned up recent (Nov 2026) third-party Monzo API client libraries with working PDF upload examples, so PDF genuinely is supported now.

## [2.5.0] - 2026-11-26

### Added
- New action, **Attach File To Matching Transaction...** (on a Monzo Account device): finds a single transaction within a given date range matching a given amount (and, optionally, a merchant name/description substring), then uploads and attaches one or more local image files to it via Monzo's own attachment API. Entirely generic - every field supports Indigo's standard `%%v:variableId%%`/`%%d:deviceId:stateId%%` substitution, so any other plugin's Action Group step (or a manually-built one) can drive it; this action has no knowledge of, or dependency on, any specific other plugin.
- An ambiguous match (more than one transaction fits the given amount/name) is treated the same as no match at all, rather than guessing which one is correct - nothing gets attached in that case.
- Only PNG/JPG/JPEG are supported, confirmed directly against Monzo's own API: it rejects PDF as a `file_type` outright with a `bad_request.bad_param.file_type` error, so a caller needing to attach a PDF must convert it to an image first.

### Why
Requested as a way to automatically attach a weekly invoice (fetched as a PDF, then converted to an image, by a separate plugin) to its corresponding incoming payment - but built generically from the outset, since this plugin is used by other people too, and the same capability is useful for attaching a receipt or document to any transaction, from any source.

## [2.4.9] - 2026-10-12

### Changed
- **Webhooks are now fully disabled**, not just hidden from the UI. `self.useWebhooks` is forced to `False` in `__init__` and in `closedPrefsConfigUi`, regardless of any stored preference from an earlier version. The local HTTP server no longer starts, and webhook registration never runs.

### Why
Webhook delivery was never reliably working end-to-end (the plugin's local HTTP server was reachable over IPv4 but Monzo's webhook POSTs appeared to be arriving over IPv6, which wasn't permitted through the firewall). On top of that, a real bug surfaced: if the plugin reloaded while the stored access token had expired, `registerWebhook()` used the stale token directly without refreshing first, producing a 401 for every account. In one observed case this happened in a tight loop across several devices within about a second, which tripped Monzo's Cloudflare-backed rate limiter (HTTP 429, "error 1015 - you are being rate limited") and cascaded into a wall of unrelated errors, some containing a full HTML error page dumped into the Event Log.

Rather than patch the retry/backoff behaviour for a feature that wasn't reliably working anyway, this release removes the risk entirely by not running the webhook path at all. Polling remains the sole data-refresh mechanism until webhooks are revisited.

### Fixed
- Webhook registration failures no longer dump raw HTML (e.g. a Cloudflare rate-limit page) into the Event Log — truncated to 200 characters. Mostly moot now the path doesn't run, but kept as a defensive improvement in case this code is reactivated in future.

### Notes
- All webhook-related code remains in the plugin (hidden behind the `useWebhooks` flag) for a future attempt, likely via a tunnel-based solution (Cloudflare Tunnel / Tailscale Funnel) rather than direct port forwarding, to sidestep the IPv6 routing issue entirely.

## [2.4.8] - 2026-07-26

### Changed
- **"Tap Approve in Monzo app" reminder banner is now shown only when actually needed.** Previously it fired every time an Auth device was saved with tokens present, regardless of whether re-approval was actually pending. Now the plugin calls `/ping/whoami` immediately after save: only shows the banner if Monzo returns 403 (which is the specific signal that the user needs to approve in the mobile app). A silent 200 = all good, no message. Any other unexpected response gets a quiet "couldn't verify tokens" note rather than the alarming red banner.

## [2.4.7] - 2026-07-26

### Added
- **Monzo Business account support.** Business accounts (`type: uk_business`, `owner_type: business`) now show up in the account picker and Auto-Create with the friendly label "Business Account" rather than a title-cased "Uk Business". Structurally identical to personal accounts (same `/balance` endpoint, same account_number/sort_code fields), so all balance display, State-column formatting, APR toggle, and trigger states work exactly as they do for personal current accounts.
- Business accounts appear alongside personal ones when auto-creating from an Auth device linked to a Monzo user who holds both. No separate OAuth client needed — one login covers all accounts owned by that user.

### Notes
- Business accounts have no pot support (pots are a personal-account feature), so no Pot devices will be auto-created for them. Expected behaviour.
- Monzo's Developer API terms still apply: only use this on accounts you personally own, and on the small set of users you've explicitly added to your OAuth client's whitelist.

## [2.4.6] - 2026-05-10

### Added
- **"Refresh All Data" menu item** under Plugins → Monzo Bank. Triggers an immediate balance + pots refresh on every Monzo Account and Pot device, without waiting for the next polling cycle. Useful when you've just made a change in the Monzo app and want the values updated straight away. Logs progress and final counts to the Event Log.

### Changed
- **Quieter transient API errors.** Previously, if Monzo briefly couldn't be reached (network blip, transient 401, 5xx), every device produced a separate `Error fetching balance: 401 - {...}` line on every polling cycle, often producing a wall of duplicate errors. Replaced with a single rate-limited line: `Transient connectivity issue talking to Monzo - will retry on next update`. Logged at most once every 10 minutes regardless of how many devices are affected. Full error details still visible at debug log level.
- Affected device's State column now shows `Connection Issue` rather than `Error: 401`.

### Hidden (not removed)
- **Webhook-related plugin preferences** (`useWebhooks`, `webhookUrl`, `webhookPort`, `webhookFullUrlDisplay`, `webhookInstructions`) — temporarily hidden in the plugin config UI. The underlying code is intact; webhook server still starts if previously enabled. Will revisit once the IPv6 routing situation is sorted.
- **Per-device "Log transactions to Event Log" toggle** (Account and Pot devices) — temporarily hidden. Polling-based transaction logging is ineffective on Monzo's Developer API due to the SCA window, and webhook delivery isn't reliably reaching the plugin yet.

### Notes
- These features can be re-exposed by removing `hidden="true"` from the relevant fields in `PluginConfig.xml` / `Devices.xml` when ready to revisit.

## [2.4.5] - 2026-05-10

### Added
- **Path-based shared secret on the webhook endpoint**. The plugin auto-generates a 24-character random URL path on first run (e.g. `/whk-aB3xK9pQrM7nVwLs2zT4yEh8/`) and uses it as the webhook URL registered with Monzo. The local HTTP handler now rejects POSTs (and GETs) to any other path with a generic 404. This protects the exposed port from random scanners on the open internet — they'll see "Not Found" rather than a working endpoint to probe.
- New plugin pref: `webhookPathSecret` — hidden, persisted across restarts. Auto-generated; never user-edited (the field is hidden in the config UI).
- New plugin pref display: read-only "Full webhook URL" field showing the complete URL with the secret path. Useful for debugging and for verifying what's been registered with Monzo.
- On config save, if the public webhook URL changes, the plugin re-registers webhooks for every Account device immediately rather than waiting for them to expire naturally.

### Changed
- The "Public Webhook URL" field is now the **base** URL only (e.g. `http://82.69.119.17:8765`, no path component). The plugin appends the secret path automatically.
- Setup instructions in the plugin config dialog updated to reflect the new behaviour and to be honest about Monzo's `/transactions` SCA limitation (polling fundamentally can't see new transactions on the Developer API).

### Notes
- Polling-based transaction logging code (added in v2.4.1) is still present but now known to be ineffective — Monzo's `/transactions` endpoint enters a "history-only" mode 5 minutes after OAuth, returning only transactions older than ~90 days. The webhook path is the only viable route for fresh transaction data on the Developer API.
- Diagnostics from v2.4.2-v2.4.4 are retained for now; will be cleaned up in a future release once webhooks are fully verified working.

## [2.4.1] - 2026-05-10

### Added
- **Polling-based transaction logging** — the Account device's "Log transactions" toggle now works even when webhooks aren't being delivered (e.g. no port forwarding, no public webhook URL, or webhooks disabled). On every balance update where logging is enabled, the plugin also fetches `/transactions?limit=30` and logs anything new since the last poll.
- **First-poll silent catch-up**: when a previously-unknown account is polled for the first time, the plugin records the current set of transaction IDs as already-seen and logs nothing. From the next poll onwards, only genuinely new transactions are logged. Prevents a flood of historical lines when the toggle is first enabled or after a restart.
- **Webhook + polling deduplication**: shared `_seen_tx_ids` cache (per account, last 200 IDs) ensures that if a webhook arrives for a transaction the polling loop has already logged (or vice versa), the second path silently skips. So you'll never see the same transaction logged twice, regardless of which path delivered it.

### Notes
- Polling cadence matches the existing balance update interval (`updateFrequency` plugin pref). With webhooks down, transaction log lines will appear that interval after the actual transaction; with webhooks working, they appear within seconds.
- Monzo's Developer API restricts `/transactions` to a 90-day window after the user's last interactive OAuth approval. If the window has expired, polling logs an explanation in the Event Log (once per account, per plugin start) and continues to function for balance updates. Re-running `oauth_helper_v2.py` resets the window.

## [2.4.0] - 2026-05-10

### Added
- **Per-device "Log transactions to Event Log" toggle** on both Account and Pot devices (default off). When ticked, every transaction processed via webhooks emits a human-readable line to the Indigo Event Log.
- Log line formats:
  - **Outgoing to merchant**: `£5.10 spent at Sainsbury's (Joint Account)`
  - **Outgoing transfer (no merchant)**: `£20.00 sent (Faster payment) (Joint Account)`
  - **Refund**: `£12.99 refund from Amazon (Joint Account)`
  - **Incoming transfer**: `£500.00 received from SALARY (Joint Account)`
  - **Generic incoming**: `£100.00 received into Joint Account`
  - **Pot deposit (account device)**: `£20.00 moved from Joint Account to Holiday Savings`
  - **Pot deposit (pot device)**: `£20.00 moved into Holiday Savings`
  - **Pot withdrawal**: `£20.00 moved from Holiday Savings to Joint Account` / `£20.00 withdrawn from Holiday Savings`
- Pot transfer logging respects each device's individual toggle: if both the account *and* the pot have logging on, two lines are written; if only one is on, only that line is. Avoids forcing a choice while preventing duplicates when only one toggle is active.
- Declined transactions (any with a `decline_reason`) are skipped to avoid log noise.

### Notes
- Transaction logging only fires for webhook-delivered events. If you have webhooks disabled and rely on polling, you'll still see balance changes but not individual transaction details, since the polling endpoint (`/balance`) doesn't return transactions.

## [2.3.4] - 2026-05-10

### Added
- **Estimated APR field on Account devices.** Sanity-check estimate of `balance × (1 + APR/100)` — i.e. "balance + 12 months of interest at this APR". Mainly useful for Flex/credit accounts, since the Monzo Developer API doesn't expose Flex's actual interest figure. Leave blank on current/joint accounts.
- **New `balanceWithEstApr` device state** (Number) — populated whenever balance updates. Always available for triggers (e.g. "alert me if balanceWithEstApr exceeds £500"), regardless of what's shown in the State column.
- **Per-device toggle: "Show APR-adjusted in State column"** (default on, only meaningful when APR is set). When ticked, the State column shows the APR-adjusted figure (`£130.00`); when unticked, the raw balance (`£100.00`). The plugin-level "Show balance in State column" toggle still wins — if that's off, neither figure is shown.

### Notes
- This is **not** what the Monzo app shows for Flex. The Monzo app calculates per-purchase splits over different terms (3/6/12/24/36 months), each with its own rate, plus daily interest accrual. A flat APR multiplier doesn't replicate that. Treat this as a rough sanity-check, not an accurate balance figure.
- APR field validation: must be numeric (e.g. `30` or `30.5`), or blank. Non-numeric values are rejected at save time.

## [2.3.3] - 2026-05-10

### Fixed
- **Auto-Create buttons no longer require a save round-trip.** Previously, pasting fresh tokens into a saved Auth device and clicking Auto-Create Accounts would log "no valid access token - check the Auth device" because the handler only read saved props. The button handlers now use the form's current values for the access token if present, falling back to the saved values otherwise. Same approach as Test Connection. The "Save the device first" message still appears for genuinely new devices that haven't been saved at all (we need a real device ID to link auto-created accounts to).

### Added
- **"Tap Approve in Monzo app" reminder shown every time an Auth device is saved** with tokens present. Logged as a clear three-line banner in the Event Log. Catches the common case where someone pastes fresh OAuth tokens but forgets the in-app approval step, which would otherwise produce a stream of mysterious 403s on every API call. Test Connection is mentioned as the verification path.

### Changed
- Default `tokenExpires` (used when tokens are pasted into the Auth device with no expiry recorded) raised from 6 hours to 28 hours. Monzo's confidential-client access tokens are issued with ~30 hour lifetimes; the old 6h default forced an unnecessary early refresh.

## [2.3.2] - 2026-05-10

### Fixed
- **Critical: refreshToken could get blanked under concurrent refresh attempts.** Each Account/Pot device runs its own polling thread. When `tokenExpires` ticked past, multiple threads would simultaneously call `refreshAccessToken()` and POST the *same* (single-use) refresh token to Monzo. The first call won; the rest got error responses. The plugin then wrote `token_data.get("refresh_token")` (which returned `None` for failed responses) directly into the device's `refreshToken` prop, race-overwriting the winning thread's saved value with empty. Once blanked, every future refresh would fail with "missing on auth device: refreshToken". Symptoms: the access token kept working for hours afterwards (so balances still updated), masking the underlying problem until the access token also expired.
- `refreshAccessToken()` is now serialised per Auth device using a `threading.Lock`. The second thread to acquire the lock checks whether another thread has just refreshed (via `tokenExpires` being newly in the future) and returns success without burning the new refresh token.
- `refreshAccessToken()` now writes defensively: if Monzo's response is non-200, or if a 200 response is missing `access_token` or `refresh_token`, the plugin returns False and **does not modify any saved credentials**. Previous behaviour silently blanked fields when the response was unexpected.
- "Cannot refresh token - missing on auth device" log line is now rate-limited to once per 6 hours (matching the auth-required banner). Previously this would print on every polling cycle for every Account and Pot device, producing dozens of identical errors.

### Notes
- If your Auth device currently has a blank `refreshToken`, you'll need to re-run `oauth_helper_v2.py` once to get fresh tokens, paste them in, save. After that, v2.3.2 prevents this from recurring.

## [2.3.0] - 2026-05-09

### Added
- **Auto-create devices** — three new buttons that fetch your Monzo accounts and pots and create the corresponding Indigo devices for you, instead of clicking through the device-creation dialog one by one.
  - On the **Monzo Authentication device**:
    - **Auto-Create Accounts** — creates one Account device per active Monzo account.
    - **Auto-Create Accounts AND All Pots** — same as above, but also creates a Pot device for every active pot in every account.
  - On each **Monzo Account device**:
    - **Auto-Create Pots for This Account** — creates one Pot device per active pot in that account.
- **Custom name templates** for auto-created devices, configured on the Auth device:
  - **Account name template** (default: `Monzo - <Account Type>`). Tokens: `<Account Type>`, `<Last 4>`, `<Account ID>`.
  - **Pot name template** (default: `Monzo - <Account Type> - <Pot Name>`). Tokens: same as accounts plus `<Pot Name>`.
  - Substitution is purely literal — for example, `<Last 4>` for a Monzo Flex account (which has no traditional account number) becomes empty rather than getting cleaned up. Pick a template that suits your account types.
- Auto-created devices land in the **same folder as the Auth device** they were created from, and are linked automatically — Account devices have their `authDevice` populated, Pot devices have their `accountDevice` populated.
- Existing devices are detected by Monzo account/pot ID and skipped; the Event Log reports `created` / `skipped` / `errors` counts.

### Notes
- You must save a new Auth device before the auto-create buttons will work — they need the device's saved ID and folder.
- Closed Monzo accounts and deleted pots are filtered out automatically.
- Device names are made unique by appending `(2)`, `(3)`, etc. if a name already exists in Indigo.

## [2.2.2] - 2026-05-09

### Fixed
- **State column still empty after v2.2.1 for existing devices.** Adding `<UiDisplayStateId>` to Devices.xml only affects *new* devices — Indigo bakes the value into the device record at creation and doesn't retrofit existing devices when the XML changes. v2.2.2 calls `dev.stateListOrDisplayStateIdChanged()` in `deviceStartComm` for any device whose `displayStateId` is blank, prompting Indigo to re-read the plugin XML and apply the current value. Existing devices self-heal on next plugin start; no need to recreate them.

## [2.2.1] - 2026-05-09

### Fixed
- **State column was empty for all Monzo devices in v2.2.0.** Indigo decides what to display in the State column based on a device type's `<UiDisplayStateId>` element, not the first declared state. The plugin had been relying on undocumented default behaviour, which broke when the state ValueTypes were changed in v2.2.0. All three device types (Auth, Account, Pot) now explicitly declare `<UiDisplayStateId>status</UiDisplayStateId>`, restoring the expected behaviour.

## [2.2.0] - 2026-05-09

### Added
- **"Show balance in State column" plugin preference** (default: on). When disabled, accounts show "Connected" and pots show their pot name instead of `£X.XX` in the State column. Useful if your Indigo dashboard is on a screen visible to others.
- Toggling the preference triggers an immediate refresh of all Monzo devices, so the State column updates straight away rather than waiting for the next polling cycle.

### Changed
- **`balance`, `totalBalance`, `spendToday` and pot `balance` state ValueTypes are now `Number` instead of `String`.** This means triggers can do proper numeric comparisons (e.g. "if balance < 100") rather than string matching. Indigo migrates existing devices automatically; existing triggers built on the old string states should be reviewed.
- Balance states now set `uiValue="£X.XX"` so the formatted display string still appears in the State column / inspector while the underlying value is numeric.

## [2.1.0] - 2026-05-09

### Added
- **Test Connection** — verify your Monzo OAuth credentials without waiting for the next polling cycle. Available in two places:
  - **Button on the Monzo Authentication device config dialog** — operates on whatever's currently in the form fields, so you can test tokens you've just pasted in *before* saving the device.
  - **Plugins → Monzo Bank → Test Connection...** menu — pick a saved Auth device from a dropdown and test it.
- The test calls Monzo's lightweight `/ping/whoami` endpoint (no balance fetched, no rate-limit cost). On a 401 it transparently attempts a single refresh-and-retry. On 403 it gives a clear "tap Approve in the Monzo app" message. Results are written to the Indigo Event Log including the `user_id` and `client_id` returned by Monzo.

## [2.0.5] - 2026-05-09

### Fixed
- **Critical**: Plugin no longer force-refreshes the access token on first use when `tokenExpires` is empty. Previously, pasting fresh tokens from the OAuth helper into the Auth device would cause the plugin to immediately try to refresh them, and any failure (e.g. transient network blip, missing field, rate limit) would discard a perfectly valid access token and trigger the "Authentication Required" banner.
- **Critical**: When a token refresh fails, the plugin now falls through and tries the existing access token instead of bailing out. If the token really is dead, the API returns 401 and we then show the auth-required banner — but we no longer punish working tokens for refresh hiccups.
- `validateDeviceConfigUi()` now auto-populates `tokenExpires` to "now + 6 hours" when an Auth device is saved with tokens but no expiry. This matches Monzo's default access token lifetime and prevents the issue above for anyone using the OAuth helper script.

### Added
- Specific 401 detection in `updateAccountData()` and `updatePotData()`: on 401, the plugin attempts a refresh and retries the call once before declaring authentication failed.
- 403 handling with a clearer message — Monzo returns 403 when the user hasn't tapped "Approve" in the mobile app after a fresh OAuth grant. Device status now shows "Approve in App" instead of a generic error.
- `refreshAccessToken()` now logs *which* credential is missing (refreshToken / clientId / clientSecret) instead of a generic "Missing credentials for token refresh".
- Auth-required banner extracted to `showAuthRequiredBanner()` helper for reuse and consistent rate-limiting.

### Changed
- "Access token refreshed successfully" demoted from `indigo.server.log` to `debugLog` — it was being logged twice on every refresh and added noise.
- Auth-required banner now references `oauth_helper_v2.py` (the actual filename) instead of `oauth_helper_standalone.py`, and includes step 5: "Open Monzo app and tap Approve".

## [2.0.4] - 2024-11-26

### Changed
- **Error Rate Limiting**: Token authentication errors now only appear once every 6 hours (previously 1 hour)
- Reduced log spam for multiple devices when authentication fails

## [2.0.3] - 2024-11-26

### Changed
- Version bump for stability release
- Fixed Devices.xml for Indigo 2025.1 compatibility (ControlPageLabel requirement)

## [2.0.2] - 2024-11-26

### Fixed
- **Rate-Limited Error Messages**: Token authentication errors now only appear once per hour instead of spamming the log
- Improved error messaging with clear instructions on how to re-authenticate
- Device status shows "Auth Required" instead of generic error when tokens expire
- Reduced log verbosity for token refresh failures

### Changed
- Authentication error message now includes step-by-step re-authentication instructions
- Error messages suppressed in debug mode to reduce noise
- More user-friendly status messages on devices

## [2.0.1] - 2024-11-26

### Fixed
- **Network Error Handling**: Added graceful handling for DNS resolution failures and network timeouts
  - Catches `requests.exceptions.ConnectionError` (DNS/connection issues)
  - Catches `requests.exceptions.Timeout` (slow API responses)
  - Shows simple "Network connection issue - will retry on next update" message
  - Prevents massive stack traces from spamming the log
  - Automatically retries on next update cycle
  - Preserves last known device state during network issues

### Technical Details
- Updated `updateAccountData()` method with specific exception handling
- Updated `updatePotData()` method with specific exception handling
- Network errors now log at INFO level instead of ERROR level
- Full stack traces only shown for unexpected errors

## [2.0.0] - 2024-11-23

### Added
- **Webhook Support**: Real-time updates when transactions occur
- **Automatic Webhook Registration**: Plugin registers webhooks with Monzo automatically
- **Webhook Server**: Built-in HTTP server on port 8765 (configurable)
- **Fallback Polling**: Automatically uses polling if webhooks unavailable
- **Separate Pot Devices**: Each pot gets its own device with full state tracking
- **Token Auto-Refresh**: Fixed token expiry issues from v1.x
- **Plugin Configuration**: New webhook settings in plugin preferences

### Changed
- Default polling interval increased to 60 minutes (when not using webhooks)
- Improved error handling and logging
- Better account type detection (including Rewards accounts)

### Fixed
- Token refresh logic (no more 401 errors)
- Rewards account friendly names

## [1.1.0] - 2024-11-23

### Fixed
- **Token Refresh Logic**: Fixed critical issue where expired access tokens were not being refreshed properly
- Added `getValidAccessToken()` helper method
- Token refresh now happens proactively (5 minutes before expiry)

## [1.0.0] - 2024-11-23

### Added
- Initial release
- OAuth authentication support
- Account balance monitoring
- Pot balance tracking (as dynamic states)
- Manual refresh actions
