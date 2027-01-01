# Optional accounts: synced workspace and Scout inbox

Ghostless works fully as a guest. Accounts are an **opt-in, server-side feature that is off by
default**. When an operator enables them, a job seeker can sign in with the operator's own
OpenID Connect (OIDC) provider and get:

- **Saved scouts**: the same literal Career Scout rules (required, preferred and excluded phrases plus age filter), stored on the server.
- **In-app inbox**: new accounts start with background checks on. Pause them during onboarding or in Profile. Checks add *new*, source-verified matches for each enabled scout. Email digests remain a separate opt-in. Ghostless never submits applications.
- **Tracked roles**: status and a private note per indexed listing, synced across browsers and devices with conflict detection.
- **Profile and preferences**: display name, turn background checks on or off, and opt-in usage metrics.
- **Feedback, export and confirmed deletion** of all Ghostless account data.

Guest data on a browser (résumé text, the local tracker and notes, referral drafts, saved searches)
is **never uploaded or copied** into an account. Only what the user saves while signed in is stored.
The CLI, RSS feeds and MCP server never use accounts.

## Configuration

Accounts activate only when **all** of these are set and valid. By default, a missing or invalid value keeps
accounts disabled (the guest app is unchanged and `GET /api/account` reports `enabled: false`).
Problems are logged by name only, without values.

| Variable | Meaning |
|---|---|
| `SAAS_ENABLED` | Must be `1`. |
| `SAAS_OIDC_ISSUER` | Exact issuer URL of your OIDC provider/tenant (HTTPS; plain HTTP only for loopback testing). Discovery must return the same issuer. |
| `SAAS_OIDC_CLIENT_ID` / `SAAS_OIDC_CLIENT_SECRET` | The **Ghostless-specific** confidential client registration. |
| `SAAS_PUBLIC_ORIGIN` | Public origin of this deployment, for example `https://ghostless.example.com` (no path). The redirect URI is exactly `<origin>/auth/callback`. Writes must come from this origin. Plain HTTP is accepted only for loopback development: `http://localhost[:port]`, a loopback IP, or exactly `http://ghostless.localhost[:port]` (an optional local host name; see Local testing). |
| `SAAS_DATABASE_URL` | Use a **separate Postgres database** for hosted use. Non-loopback PostgreSQL URLs must explicitly specify `sslmode=require`, `verify-ca` or `verify-full` (preferred). Local `sqlite:///absolute/path.db` files are supported. In-memory databases are rejected. |

Optional tuning: `SAAS_INBOX_CHECK_MINUTES` (default 30, minimum 5) and
`SAAS_INBOX_FIRST_DELAY_SECONDS` (default 60). Accounts are always disabled in synthetic demo mode.

Install the account libraries with `pip install "ghostless[saas]"` (or
`pip install -r requirements-saas.txt`). The Docker image already includes them; they remain inactive
until configured. A plain `pip install ghostless` (guest-only) still works without them, and the
wheel ships the public ATS catalog (`jobos/_catalog/public_index.json`), so live index mode starts
from any working directory.

### Identity provider registration

Register a confidential web client for Ghostless with your provider:

- Grant: authorization code with PKCE (S256). Scope: `openid email`. Only an ID token with `email_verified: true` and a valid address can prefill the notification address at account creation. Existing preferences are preserved.
- Redirect URI: exactly `<SAAS_PUBLIC_ORIGIN>/auth/callback`. If `PUBLIC_BASE_URL` and
  `SAAS_PUBLIC_ORIGIN` differ, register the callback on the account host, not the public site.
- Asymmetrically signed ID tokens (for example RS256/ES256), published in the provider's JWKS.

Ghostless keeps its own server-side sessions with a **host-only** cookie and stores account data in its
own database. Deleting Ghostless data does not change the user's identity provider account.

**Optional registration guard.** Pin `SAAS_EXPECTED_OIDC_ISSUER` and `SAAS_EXPECTED_OIDC_CLIENT_ID`
to the issuer and client ID from the known-good Ghostless registration. Do not derive them from the
active settings at startup. Setting either variable, even to an empty string, requires `SAAS_ENABLED=1`,
valid account settings and both nonblank pins. They must match `SAAS_OIDC_ISSUER` and
`SAAS_OIDC_CLIENT_ID` exactly, including case and trailing slashes, with no surrounding whitespace.
A mismatch stops startup before the account database is opened or migrated. If accounts cannot
initialize, startup also fails. Leave both pins unset for the default guest fallback.

### Custom domain and branded Entra External ID

1. Point your Ghostless hostname (for example `jobs.example.com`) at its HTTPS ingress. Validate domain ownership, bind a certificate, redirect HTTP to HTTPS and have the trusted reverse proxy **overwrite** `X-Forwarded-Proto`. Set both `PUBLIC_BASE_URL` and `SAAS_PUBLIC_ORIGIN` to `https://jobs.example.com`. The former is used for canonical links and the sitemap. The latter is the exact sign-in and write origin.
2. In a dedicated [Entra external tenant](https://learn.microsoft.com/entra/external-id/customers/how-to-create-external-tenant-portal), register Ghostless as a confidential **Web** application with `https://jobs.example.com/auth/callback`. Use authorization code + PKCE, not implicit flow. Add the app to a [sign-up/sign-in user flow](https://learn.microsoft.com/entra/external-id/customers/how-to-user-flow-sign-up-sign-in-customers). No Graph or email permissions are needed.
3. Configure the tenant's **Company branding** (Ghostless name, logo, colors, help, `/privacy` and `/terms` links). For an optional branded login hostname such as `login.example.com`, follow [External ID custom URL domain setup](https://learn.microsoft.com/entra/external-id/customers/how-to-custom-url-domain): verify DNS, configure the Front Door origin and certificate, enable the domain and check its discovery metadata.
4. Set `SAAS_OIDC_CLIENT_ID` and the secret **value** in a secret store. Set `SAAS_OIDC_ISSUER` to the exact tenant-specific v2 issuer, not `common`, the app origin or a guessed vanity URL. Verify `<issuer>/.well-known/openid-configuration` advertises that same issuer, that the authorization endpoint uses the intended branding, and that ID tokens agree. Do not override issuer checks. Changing issuer changes account identity. Test sign-in, sign-out and renewal before switching traffic.

HTTPS requests and deployments configured with an HTTPS origin send one year of HSTS **including subdomains**; ensure those hosts support HTTPS first. HTML uses a fresh script nonce and private revalidation, so proxies must not cache HTML across visitors or replace its CSP. SVGs are sandboxed. Provider checkout and sign-in use top-level navigation, not embedded forms or third-party scripts. Redact authorization callbacks, cookies, billing URLs, provider payloads and secrets from proxy logs.

The CLI disables Uvicorn proxy-header rewriting. Set `TRUSTED_PROXY_HOPS` to the number of trusted reverse proxies appending to `X-Forwarded-For` (0 for direct access; defaults to 1 on Azure Container Apps). Count from the right, including the immediate peer. Only increase this when direct access around those proxies is blocked. Overwrite forwarded host headers at the edge. If `GHOSTLESS_PROXY_SECRET` is set, the trusted proxy must strip client-supplied `X-Ghostless-Proxy-Secret` and inject the matching value from its secret store. Never expose it in browser code or repository config. Requests to IP-limited routes without that value are rejected.

**Changing hosts.** Register the new callback before moving traffic. Keep the
issuer, client registration and database stable. Preserve the browser's Host or
overwrite `X-Forwarded-Host` with that one host at the trusted edge. Do not
forward cookies, callback parameters or email tokens to a different origin.
Sign out on the old host before switching if possible. A retired host no longer
shows a private Workspace; its account check clears the old browser cookie, not
sessions on other devices. Sign in again on the current account host. Guest
searches and tracker data remain on their original browser origin.

Both configured public and account hosts still support guest confirmation.
Keep existing unsubscribe endpoints reachable, including one-click POST.
Pending confirmation links opened on a retired host offer a clean link to the
current site instead of submitting a form that cannot pass the Origin check.
Request a new alert there after the five-minute resend interval and confirm
the newest email. Visiting the old link neither activates nor resends an alert.

### Plans and billing

`/pricing`, `/privacy` and `/terms` are public, appear in the footer and sitemap, and use `SAAS_SUPPORT_EMAIL` (default `harshkedia600@gmail.com`). Review the policies, support address, monthly prices and 14-day refund commitment before launch. Refunds are handled by support at the provider, not automatically. `BILLING_MONTHLY_INR` and `BILLING_MONTHLY_USD` set the **display** amounts (defaults ₹499 and US$6). They do not create prices or convert currencies. Match them to the vendor's monthly plan and supported currencies; checkout shows the final charge and taxes.

| Configuration | Saved Scouts | Tracked roles | Email when configured |
|---|---:|---:|---|
| Billing off (default) | 10 | 500 | Opt-in |
| Free with billing requested | 3 | 50 | No |
| Pro | 25 | 500 | Opt-in |

Every plan has an in-app inbox and JSON export. Pro exports use a separate four-slot worker limit, so they do not wait behind the two Free export slots. Existing records remain readable, editable, exportable and removable after a downgrade; new records are blocked at the limit. Limits are enforced inside the account write transaction, not by the browser.
If a downgrade leaves excess Scouts, only the oldest enabled Scouts up to the limit can run. Pause an older Scout to free a slot without deleting it.

Back up the dedicated account DB first. Startup applies schema v7 transactionally on SQLite or PostgreSQL. Version 5 backfills mailbox quota keys and consolidates mixed-case board discoveries. Version 6 adds independent public history, aggregate analytics and board request tables, not linked to accounts. Version 7 records when a Workday age lower bound was first observed. It does not merge subscriptions or change delivery addresses. Do not run an older build against the upgraded database. Keep settings consistent across replicas and restart after changes.

**PostgreSQL capacity.** Each process opens one pool (1–4 connections). History
borrows the account pool when enabled; a standalone history process has the same
cap. Count processes, not containers: three replicas with one web worker each
use at most 12 slots, or 24 with two overlapping revisions. On a server with
35 ordinary slots this leaves 11, or 7 after one additional four-slot process.
Budget one slot **inside** the four for a scheduler lease even between refreshes,
leaving three for other work on the elected process. CLI processes and other
clients also consume slots.
Recalculate before increasing replicas or workers. This is a per-process bound,
not a server-wide quota. During the first rollout, count legacy pools at their
old 12-slot cap; drain or constrain old workers before allowing full overlap.

Up to 32 callers can wait for a checkout for one second (ten seconds during
migration). Exhausted, closed or over-queued pools return a non-cacheable 503
with `Retry-After: 1` for requests that need a database connection. Check state
before retrying writes. These are acquisition limits, not end-to-end deadlines.
Use a direct or session-affine database connection for session advisory locks.
Keep the lease out of transaction while idle. Release it before pool shutdown,
including on cancellation: closing a pool does not revoke checked-out loans.
Explicitly unlock before returning a lease; pool reset also clears session locks
before reuse or discards the connection on failure. SQLite does not use this pool.

### Live replica transition

The public inventory protocol uses the existing shared **v7** database. It
requires no new account migration, worker role or external service. PostgreSQL
must be session-affine: one process holds a session advisory lock on one
existing pool connection. Competing processes follow the published inventory.
An interrupted refresh cannot commit through a replacement session. With
SQLite this only works for processes sharing a history file and a filesystem
that enforces its sibling `.ingest.lock` file. Independent local files do
**not** coordinate. Never remove a lock file while processes are running.

Do not overlap an old scheduler with an elected writer. A single-active-revision
rollout can start new processes before removing old ones; zero traffic does
not mean a worker has stopped. A separate **capacity** gate applies before
each transition. In a 35-slot budget, two old 12-slot processes plus three
new four-slot processes already need 36; three of each need 48. Check the
maximum overlap including autoscaling, other clients and migrations. Do not
proceed without headroom, even when the current connection count is low.

1. Before upgrading, confirm a usable v7 backup, matching catalog, last-good
   guest reads and configured account readiness. Start a **reader-only bridge**
   with `JOBOS_DISABLE_SCHEDULER=1`, pointing at the same history database.
   It cannot crawl or send scheduled notifications. A marker-zero legacy
   snapshot can serve last-good reads, but must not report synchronized.
2. Verify old **processes** and their in-flight checks/deliveries have drained,
   not just traffic. Only then allow the new schedulers. Verify a single
   writer, a new revision, converged search/company/RSS views, account access
   and probe state. Do not promote on an empty or stale index.
3. For rollback, first run the reader-only bridge and drain **all** new
   writers and deliveries. Verify the lease was released and headroom for the
   old pools. Only then enable **one** legacy scheduler. The pre-coordination
   binary ignores the lease, marker and local visibility flag. Use separate
   disposable local mirrors; never rewind the shared database to roll back
   code. Legacy writes invalidate revision guarantees: after draining them,
   require a fresh coordinated publication before trusting synchronization.

To check the PostgreSQL lease, run this read-only query against the shared
Ghostless database during steps 2 and 3. `pg_locks` covers the whole server,
so the query is limited to the current database:

```sql
SELECT pid FROM pg_locks
WHERE locktype = 'advisory' AND granted AND mode = 'ExclusiveLock'
  AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND classid = 0 AND objid = 72620007 AND objsubid = 1;
```

The result is a point-in-time observation. One row means a coordinated writer
held the lease at that moment; no rows means none did. It is not proof that an
old scheduler stopped: a legacy scheduler ignores the lease, so still confirm
that old processes have stopped. A writer whose session ends loses the
lease and cannot commit its pending publication through another connection.
With SQLite, the lease is an OS lock on `<history file>.ingest.lock` and ends
when the owning process exits.

To sell Pro, configure accounts, set `BILLING_ENABLED=1` and choose **one** `BILLING_PROVIDER`:

| Provider | Server settings | Setup |
|---|---|---|
| `stripe` | `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID` | Recurring `price_…`, Checkout and Billing Portal. Subscribe to `customer.subscription.created`, `.updated` and `.deleted` including price items and period dates. |
| `razorpay` | `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_PLAN_ID` | Monthly `plan_…`, Subscriptions and `subscription.*` lifecycle events including activated, charged, pending, halted, cancelled and completed. Checkout uses the provider short URL (120 cycles maximum). Manage renewal directly in Profile; there is no customer portal. |
| `paddle` | `PADDLE_API_KEY`, `PADDLE_WEBHOOK_SECRET`, `PADDLE_PRICE_ID`, `PADDLE_ENV=live` (default) or `sandbox` | Recurring `pri_…`, transaction, portal-session and subscription write permissions, and `subscription.*` notifications. Configure an [approved default payment link](https://developer.paddle.com/build/transactions/default-payment-link) for this environment on a dedicated checkout page running Paddle.js. Ghostless navigates to the returned `checkout.url`; `/pricing` is **not** that payment page. |

Use Ghostless-only vendor registrations and separate sandbox and production credentials. Configure `https://jobs.example.com/api/billing/webhook/<provider>` at that provider. Keep machine clocks synchronized and pass raw request bytes and signature headers unmodified. Missing or malformed settings disable billing actions and log setting names only. If billing was requested but is misconfigured, Free caps still apply and Pro email delivery stays off. Configuration checks validate format, not vendor access.

Ghostless creates a random checkout reference under the account lock. Checkout links and browser redirects never grant access. Only a matching, signed subscription event for the configured price can grant Pro (`active` or `trialing` with an unexpired paid/trial period). Stripe and Paddle signatures have a ±300-second delivery window. Razorpay signs only the body; Ghostless checks its event creation time against the 24-hour retry window, uses `X-Razorpay-Event-Id`, and also deduplicates the signed payload hash. Receipts and state changes commit together under the account lock. Older events cannot roll back the current state. Keep webhook retries enabled and monitor delivery failures.

Cancel renewal in Profile & data before deleting an account. A subscription with renewal still active blocks deletion with `409`. Cancellation is scheduled at the provider for the end of the billing cycle. **Deleting local data does not cancel a provider charge.** Deletion removes the local subscription, email settings and profile; receipts with only provider, event ID, payload hash and receipt time remain for replay prevention. Resolve outstanding subscriptions before changing provider or price.

### Transactional email

Set a verified plain address in `EMAIL_FROM`, then configure **one** `EMAIL_PROVIDER`. No delivery is attempted without a complete configuration.

| Provider | Settings |
|---|---|
| `acs` | `ACS_EMAIL_CONNECTION_STRING` in the form `endpoint=https://<resource>.communication.azure.com;accesskey=<base64>`. Regional endpoints such as `https://<resource>.india.communication.azure.com/` are also supported. Connect a verified sending domain. Requests use the 2023-03-31 Email API and HMAC-SHA256. |
| `resend` | `RESEND_API_KEY` with sending access to the verified domain. |
| `smtp` | `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_PORT` (587 by default), `SMTP_TLS=1` (required, STARTTLS; implicit TLS on port 465). Only public addresses are allowed for SMTP and ACS. |

In **Workspace → Profile & data**, save an address you control and click **Verify email**. Open the one-use link in your signed-in browser within 30 minutes. Verification never enables digests. Changing the address clears verification and turns alerts off. A verified identity-provider claim can prefill a new account or confirm a matching saved address. Verification requests and test mail are each limited to one attempt per account every five minutes. Only verified addresses receive tests and digests.

**Guest alerts** require a configured account database, live index, background worker and mail provider, but no visitor login. `POST /api/alerts/subscribe` accepts `email`, `scope_type` (`company`, `region`, `segment`, `query`), `scope_value`, and optional `freshness` (`fresh_72h`). Custom searches are limited to 100 characters and ten terms, without links or addresses. Eligible requests, duplicates and mailbox/global limits return the same 202 response; this is not a delivery receipt.

Requests are limited to five per minute per IP, three confirmations per 15 minutes per mailbox, and three active alerts per mailbox. Quota keys ignore plus tags and, for Gmail and Googlemail, dots in the local part. Global rolling caps are `SAAS_ALERT_GLOBAL_HOURLY_CAP` (default 60) and `SAAS_ALERT_GLOBAL_DAILY_CAP` (default 250); set either to zero to pause new verification mail. The database reserves capacity before contacting the provider. Confirmation links expire after 24 hours. GET only displays a form; the same-origin confirmation POST activates the alert and sends up to three current matches. The Scout worker checks every 30 minutes by default, combining up to ten fresh listings per digest and limiting digests to two per rolling day per mailbox. Unsubscribe requires a form POST or the mail client's one-click POST. Disable URL logging for `/alerts/` paths in proxies and observability tools, and configure sender-domain DKIM signing for both unsubscribe headers.

Guest and Scout email share a rolling limit of one handoff per listing to
the same verified address for seven days. Both trim surrounding whitespace
and lowercase the address. Unlike abuse limits, this check keeps plus tags,
dots and domain names distinct. Confirmation, unsubscribe, Workspace settings
and inbox items stay independent. Only overlapping roles are omitted. Scout
emails reserve only the titles listed, not items beyond the 25-title preview.

Startup adds `digest_roles_v1` under the v7 migration lock, including on an
existing v7 store. It stores a hash of the normalized address hash paired with
the listing hash, and the attempt time. This record has no account or subscription
reference. It expires seven days after the attempt, even if the recipient
unsubscribes, disables digests or deletes their Workspace in the meantime.
Startup, guest cleanup and new reservations purge expired records. A definite
rejection releases only those roles; an uncertain reply keeps them reserved.
Neither proves delivery. Upgrade all sending processes together: older writers
do not enforce this limit. Prior guest sent marks are honored while available;
old Scout attempts lack listing IDs and are not inferred from inbox contents.

An interrupted guest digest draft (`digest_pending`) consumes no quota and marks no jobs sent.
The next check rebuilds it from currently eligible jobs and verified alerts, not a stored email.
Immediately before contacting the provider, the worker rechecks consent, duplicates and the
mailbox limit, then commits the normal v7 `digest` receipt and matches together. A definite
rejection releases that attempt for a later check. For SMTP DATA, only a 4xx or 5xx reply
confirms rejection; an incomplete or malformed status code does not. A crash after this final commit or an
uncertain provider response leaves the receipt in place: the message may have been accepted,
so Ghostless does not resend it automatically. This can miss a delivery, including if the
process stops between the final commit and the provider call.

`POST /api/alerts/subscribe`, `/api/check-url`, and `/api/events` require a configured browser Origin. Public event counters are buffered by UTC day, flushed about every 20 seconds and at graceful shutdown, and included immediately in live stats. An abrupt restart can lose the last unflushed batch. Board discovery stores at most 5,000 distinct normalized boards and counts uncached lookups only.

Enable background checks and digests separately. Each scheduled batch combines new matches across Scouts into one email per account (up to 25 titles, at most 10 digest attempts per rolling 24 hours). The first baseline, failed sources, duplicates and paused checks send nothing. Delivery runs after the inbox commit and rechecks consent and entitlement. A provider error never rolls back the inbox. Delivery is best effort, with no retry queue. Use the unsubscribe link to change preferences.

### Optional single notification pass

`jobos.notification_job.run_once(*, enabled=False, sender=None, batch_size=10)`
is a synchronous callable, not a scheduler. Nothing registers or activates it.
It requires an initialized, ready Workspace runtime sharing its migrated database
with history, demo mode off, `SAAS_ENABLED=1`, `JOBOS_LIVE_INDEX=1`, `JOBOS_DISABLE_SCHEDULER=1`
and a dedicated `JOBOS_DB_PATH` mirror. If OIDC pins are set, they must match the runtime's
registration; the scan job refuses any pinned environment. A mail-enabled store requires an explicit
synchronous `email.send`-compatible transport; without mail configuration only
inbox work runs. No provider, schedule or transport is configured by this module.

The caller owns the 30-minute cadence. `busy` and `withheld` leave work due.
`idle` rules out current candidates and retention cleanup, including expired
`digest_roles_v1` records, without loading listings.
An unchanged publication can still have eligible work. `evaluated` reports
attempt counts, not delivery. After `reconciliation_required`, inspect durable
receipts before doing anything else. Never blindly replay a pass. A definite
guest rejection can become eligible again; an uncertain acknowledgement keeps
its receipt. Scout digest failure does not undo the inbox or queue a resend.

`batch_size` (1–10) bounds Scouts and distinct verified guest addresses separately,
at most 20 digest attempts per invocation. Guest pages rotate in UTC half-hour
slots; a stable set is covered in one cycle of consecutive slots. Missed slots
and changing membership can delay coverage. The limit does not bound inventory
size, SQL scan cost or run time. It is **not** a combined provider-wide quota:
other invocations, web confirmations, manual checks and the existing scheduler
do not share this budget. Original per-account and mailbox limits still apply.

## Security model

- Authorization code + PKCE via Authlib; ID tokens verified with PyJWT against the discovered JWKS (issuer, audience, expiry, issued-at, nonce, authorized party; asymmetric algorithms only).
- One-use, 10-minute login state bound to the initiating browser by a short-lived cookie.
- Server-side sessions: random token stored only as a SHA-256 hash, 30-day absolute and 7-day idle expiry, revoked on sign-out and deletion, rotated at sign-in.
- Cookies: `HttpOnly`, `Secure`, `SameSite=Lax`, host-only (`Path=/`, no domain). On HTTPS origins they are `__Host-` prefixed; on the loopback development origins above the prefix is omitted but they stay `Secure` (browsers treat `localhost` and `*.localhost` as secure contexts).
- Every signed-in write requires `Origin == SAAS_PUBLIC_ORIGIN` and a per-session `X-CSRF-Token`. Provider webhook requests use raw-body signature verification instead.
- Account data is keyed by verified issuer + subject + product (`ghostless`). Individual reads and writes are scoped to the signed-in account on the server. Employer insights show only groups meeting the privacy threshold within the same product and issuer.
- Concurrent devices: every write for an account first takes a lock on that account's row (`SELECT … FOR NO KEY UPDATE` on Postgres; SQLite allows one writer at a time), and versioned updates are additionally conditional on `version = base_version`. Lost updates, duplicate scouts and exceeding per-account limits are therefore impossible even across processes. Simultaneous first sign-ins of one identity converge on one account through an upsert.
- Private responses (`/auth/*`, `/api/account`, `/api/me/*`) are `Cache-Control: no-store`. Logs never include tokens, codes, subjects or cookies.

## HTTP endpoints

| Method and path | Purpose |
|---|---|
| `GET /auth/login` | Start sign-in (15 attempts per IP per minute). Optional `next` accepts only known Ghostless locations and is bound to the one-use state. |
| `GET /auth/callback` | Finish sign-in, then redirects to `/?signin=welcome\|ok\|cancelled\|failed\|expired`. |
| `POST /auth/logout` | Revoke the session (origin + CSRF). |
| `GET /api/account` | Public status including `billing` (enabled, provider, plan, status, period end and limits); when signed in also profile, email availability, counts, limits and the CSRF token. |
| `PUT /api/me/profile` | Update display name, `notification_email`, `email_alerts_enabled` and preferences (`base_version` for conflicts). |
| `POST /api/me/email/request-verification`, `/api/me/email/verify`, `/api/me/email/test` | Request and confirm a signed verification link, or test a verified address. |
| `POST /api/me/billing/checkout`, `/api/me/billing/portal`, `/api/me/billing/cancel` | Start or resume checkout, open an authenticated portal or cancel at period end. |
| `POST /api/billing/webhook/{provider}` | Signed subscription events, up to 1 MiB. |
| `GET/POST /api/me/scouts`, `PUT/DELETE /api/me/scouts/{id}` | Manage scouts. |
| `POST /api/me/scouts/{id}/check`, `GET /api/me/scouts/{id}/matches` | Check now (30 s cooldown) and view current matches. |
| `GET /api/me/inbox`, `POST /api/me/inbox/read`, `DELETE /api/me/inbox/{id}` | Inbox, read state and dismiss. |
| `GET /api/me/tracked`, `PUT/DELETE /api/me/tracked/{job_hash}` | Tracked roles (`base_version` for conflicts). |
| `GET/POST /api/me/outcome-insights` | Private preview only: read grouped invitations and your report months, explicitly share one report or withdraw it. No query parameters. |
| `POST /api/me/feedback` | Feedback (idea, problem or praise). |
| `GET /api/me/export` | Download Ghostless account data as JSON, twice per minute per account. |
| `POST /api/me/delete` | Delete everything; body must be `{"confirm": "delete my ghostless data"}`. |

A stale `base_version` returns `409` with the current server copy. The UI shows both versions and lets
the user keep their edit or use the latest one; nothing is silently overwritten.
Account request bodies are limited to 64 KiB. Login and export rate limits are per process. Configure trusted ingress proxy handling so the ASGI client address is accurate; raw client-supplied forwarding headers are not trusted by these routes.

## Inbox behaviour and limits

- Background checks are **on for new accounts**. Users can pause them during onboarding or in Profile & data, and turn them back on there, when saving a scout, or from the inbox or scouts banner. Existing accounts keep their stored choice. While checks are off (or a scout is paused) a saved scout is not checked at all: no baseline is recorded, the UI labels it "Checks off" or "Paused" and says how to turn checks on, and manual checks return `409` with that guidance.

- A scout's first check records a **baseline** of current matches without notifying. Later checks add only listings not seen before (deduplicated per account).
- Only listings from **source-verified** boards are added. Listings from boards whose last check failed or is unknown are skipped and not marked as seen, so they are reconsidered once the source recovers. Status shows `partial` when this happens.
- If the live index is empty or refreshing, checks wait and retry without advancing state. A failed check records an error and keeps the previous seen state.
- Each run adds at most 25 new items per scout; any remainder is added on the next run.
- Pausing a scout or pausing background checks in the profile stops checks without deleting anything. Matching runs outside the database transaction; results are written only if, under the account lock, the scout still has the matched version and neither it nor the inbox was paused or deleted meanwhile. An in-flight check therefore cannot repopulate a baseline that was just reset by an edit. Manual checks of a paused scout return `409`. A failed background check is marked `error` only under the same guard, so a paused or edited scout never shows a stale failure; if recording the failure itself fails, a warning naming only the exception type is logged and the scout is retried next run.
- Metric actions (including marking inbox items read and manual checks) take the same account lock before reading the metrics opt-in, so a concurrent opt-out cannot leave an activity day behind.
- "Seen" markers for listings still in the live index are refreshed and never expire, so long-running listings are not announced again as new. Markers for listings absent from the index expire after 120 days.
- Criteria are stored in the compact `a,b` form, the same 160-character limit that RSS links use.
- In addition to the plan limits above: 2,000-character notes, 500 kept read inbox items, 10 feedback messages per day (1,000 characters).
- In live mode only the elected owner runs scheduled Scout and guest alert checks every `SAAS_INBOX_CHECK_MINUTES`, outside ingestion and only on an applied, synchronized revision. Account and recipient deduplication still applies. This is not an exactly-once guarantee for a message already in flight to a provider. Non-live Workspace checks remain process-local.

## Employer insights (isolated preview)

**Off by default; not available for production collection.** Only a configured
Workspace with `SAAS_OUTCOME_INSIGHTS=1` and a loopback `SAAS_PUBLIC_ORIGIN`
(including `ghostless.localhost`) can collect or show groups. Use synthetic
fixtures and a disposable account database only. Restart all replicas together.
The pilot creates two additive, versioned tables under the startup migration
lock on SQLite or PostgreSQL, not a new shared history version. With the flag
off, no pilot tables are created. An existing pilot store stays available for
private export and withdrawal, not new reports or group results.

The signed-in `GET /api/account` response advertises `outcome_insights: true`
only for the preview or to withdraw an existing report. Opening **Workspace →
Profile & data → Employer insights** does not enroll anyone. Share only if you
received an interview invitation this UTC month as the first substantive reply
to your own application. Ignore automatic receipts; skip uncertain cases.
Check the consent box and choose
**Share this report** for that report alone. Neither metrics, email, sign-in
nor any past or future tracker action grants consent. There is no import.

To share, POST JSON (512 bytes maximum) with only `action: "share"`,
`consent: true`, `notice: "first-interview-invitation-v1"`, the current
`month` (`YYYY-MM`), a `company`
slug from the local catalog and a `wait` from application to invitation:
`week` (0–7 days), `month` (8–30) or `later` (31+). The report links these
choices to your account. No exact dates, job IDs, links, contacts, messages,
notes or résumé content are accepted. Do not log request bodies. Both actions
require the Workspace Origin and CSRF token. Accounts must be seven days old
to share, with one report across all companies per UTC month.

**Withdraw** sends only `action: "withdraw"` and `month`. It deletes your
report immediately; the next read recomputes results. Already viewed results
cannot be recalled. The separate account/month quota remains to prevent replay.
Export includes your reports and quota months. Account deletion removes both.
Rows older than the previous month are excluded from results and purged on
the next enabled startup or successful share; an idle or paused store may
retain them until then. Use withdrawal or deletion for immediate removal.

Results cover the previous **complete UTC reply month** only. Each company
and wait range needs at least **10 distinct accounts**; counts are banded
(10–19, 20–49, 50+). No totals, custom cuts, rates or individual results are
published. Accounts are not verified unique people. Reports are voluntary,
unverified and limited to invitations, not a typical wait for all applicants
or proof of hiring intent. A missing group says nothing about an employer.

## Metrics and feedback

Metrics are **opt-in** (profile setting, off by default). For opted-in accounts Ghostless records
only the UTC day an account performed a meaningful action (saving or checking a scout, tracking or
updating a role, reviewing the inbox) and anonymous per-day action totals. No search terms, roles,
notes, identity claims or IP addresses are recorded. Turning metrics off deletes that account's
activity days. Anonymous action totals have no account reference and remain after deletion.

Operators can read aggregates (distinct active and returning accounts, action totals) and recent
feedback using an existing, migrated database. `accounts-report` only reads data; it never creates
or upgrades the schema. Use a read-only database role and supply the URL through a secret store.

```bash
ghostless accounts-report --days 28 --feedback 20
```

The hosted `/privacy` and `/terms` pages describe the operator, regions, backup retention, support
commitments and payment policies of the official Ghostless service. Self-hosters must review these
details for their own deployment and set `SAAS_SUPPORT_EMAIL` to a monitored mailbox. Requests for
identity deletion, employer corrections and refunds go to that mailbox; they are not automated.

## Local testing

Everything below runs on loopback with synthetic data, a disposable database and an isolated test
OIDC provider (`tests/oidc_test_provider.py`). No real identities or external services are used.

```bash
pip install -e ".[dev,saas]" playwright && python -m playwright install chromium

# Automated: protocol, isolation, persistence, concurrency, inbox, export/deletion (50+ tests)
pytest tests/test_accounts.py tests/test_commerce.py tests/test_seo.py
# Automated browser journey: two customers, cross-device sync, conflict, logout, deletion
pytest tests/test_accounts_browser.py
# Storage and concurrent-device contract against a disposable Postgres database (cases are
# reported as skipped unless this is set; CI runs them against a throwaway postgres:16 service)
SAAS_TEST_POSTGRES_URL=postgresql://postgres@localhost:5432/ghostless_test pytest tests/test_accounts.py tests/test_commerce.py -k postgres -rs
```

Manual run (two terminals):

```bash
# Terminal 1: local test identity provider
python tests/oidc_test_provider.py --port 9400 \
  --client ghostless:dev-secret:http://localhost:8765/auth/callback

# Terminal 2: Ghostless with accounts enabled (live index mode)
SAAS_ENABLED=1 SAAS_OIDC_ISSUER=http://127.0.0.1:9400 \
SAAS_OIDC_CLIENT_ID=ghostless SAAS_OIDC_CLIENT_SECRET=dev-secret \
SAAS_PUBLIC_ORIGIN=http://localhost:8765 SAAS_DATABASE_URL=sqlite:///./state/accounts-dev.db \
python -m jobos live --port 8765
```

Open `http://localhost:8765` (use `localhost`, not `127.0.0.1`, so the browser keeps the Secure
cookie on loopback), choose **Sign in**, enter any test user ID, and use the same ID in another
browser profile to verify sync. Use a different ID to verify a second customer sees nothing.
The test provider does not keep its own sign-in session, so it asks for the user ID on each sign-in.

Optionally, to use a dedicated local host name during development, register
`http://ghostless.localhost:8765/auth/callback` with the provider instead, set
`SAAS_PUBLIC_ORIGIN=http://ghostless.localhost:8765` and open that address. Browsers resolve
`*.localhost` to loopback; keep the issuer on `127.0.0.1` or `localhost` because the server itself
fetches it.

## Known limitations

- Postgres support uses `psycopg` 3 and the same migrations. The storage and concurrent-device contract was run against a disposable local Postgres 16 and is part of CI. No hosted deployment has been tested.
- No provider-initiated (back-channel) logout: signing out of the identity provider does not end an existing Ghostless session until it expires or the user signs out here.
- Inbox items reflect what Ghostless indexed, not the employer's publication date. Users should confirm availability with the employer.
- Billing and mail tests use mocked providers. Test checkout, webhooks, cancellation and mail in your provider test environment before accepting payments.
