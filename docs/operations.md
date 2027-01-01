# Operating a Ghostless live index

[Setup](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md) · [Storage and upgrades](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#storage-and-upgrades) · [Health checks](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#health-and-rollout-checks) · [Refresh policy](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#refresh-policy) · [Private reports](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#private-reports)

The public website, a self-hosted index and a local installation are separate.
Publishing a Python package or container does not replace a running backend.
Before an upgrade or rollback, [check capacity and drain the old workers](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#live-replica-transition).
Zero traffic is not proof that crawls or deliveries have stopped.

## Storage and upgrades

Live mode keeps public observations, not applications, in schema v7. Back up the
database before upgrading. When Workspace is enabled the existing account pool
is reused. Otherwise configure `GHOSTLESS_HISTORY_DATABASE_URL` (or `DATABASE_URL`)
for a dedicated database, or leave both unset for `ghostless_history.db` beside
the local index. Remote PostgreSQL needs TLS and the `saas` extra. Use persistent
storage for hosted deployments. Demo mode writes no history.

Only complete board checks can mark a disappearance. Changed listings sync each
crawl, unchanged records at least once per day. Live replicas need the **same**
history database and catalog, and separate local SQLite indexes. One process
owns scheduled ingestion and notifications. Parsed batches stay private until
the full refresh, public observations, rollups and revision commit together.
Followers check for a new revision every 15 seconds, even with a warm index.
A failed publication leaves the last committed inventory available.

On memory-constrained live replicas, set `JOBOS_COMPRESS_JOBS_CACHE=1` to
compress the 128-entry anonymous `/api/jobs` response cache in memory. This
trades CPU for smaller cached bodies, not smaller HTTP responses. The default
is uncompressed. Cookies and authorization headers still bypass the cache;
the setting does not change polling, freshness, response bytes or ETags.

The 72-hour restore limit also applies to retained observations on warm readers;
leaving that window is not a closure. A snapshot under four hours old defers the
next crawl when every catalog board has a restored check or a recorded cooldown
skip. A failed check is not a new board. Otherwise the crawler starts after
five seconds, prioritizing missing boards while restored
listings stay available. With the scheduler enabled and no listings to restore, reports show
`503` with `Cache-Control: no-store` during that delay and the first crawl.
An unavailable history database does not replace local results.
For a hosted upgrade or rollback, follow the [writer drain and pool gates](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#live-replica-transition).
See [observation definitions and sample gates](https://github.com/hkedia08/ghostless/blob/main/docs/data-dictionary.md).

### Optional services

**Run Ghostless as a standalone service.** Hosted accounts use a dedicated PostgreSQL 16 database. Ghostless serves a Content Security Policy (CSP) and sends HSTS over HTTPS. [Free and Pro tiers](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#plans-and-billing) support Stripe, Razorpay or Paddle. **Billing is off unless configured.** Filtered RSS feeds and the MCP server work without an account.

See [account configuration](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#configuration)
for the opt-in Workspace and [custom domains and HTTPS](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#custom-domain-and-branded-entra-external-id)
for the proxy and identity-provider requirements.

Set `GHOSTLESS_WEBHOOK_URL` (HTTPS Slack, Discord, Telegram, or JSON webhook) for real-time alerts whenever fresh `HOT` roles drop.

## Health and rollout checks

The Openings UI uses `GET /api/stats/live?summary=true` for local counts and
crawl progress without loading event totals. It polls only during indexing,
after five seconds with no results or 15 seconds with results, and pauses in
hidden tabs. `GET /api/companies?has_jobs=true&page_size=500&picker=true`
projects the company name, career URL and current count. The default API
responses still include full details.

- Use **`/livez` only** for startup and restart probes. It never checks storage,
  contacts an employer, or waits for a crawl. Restarting a warming replica can
  prevent its first publication.
- `/readyz` returns **503** for unreadable SQLite, explicitly enabled accounts
  that failed initialization (including an incompatible schema), or no published
  live inventory. An empty local workspace and intentionally disabled accounts
  are valid. Successful SQLite checks are cached for at most ten seconds; the
  snapshot and refresh state are reassessed on every request.
- `/healthz` adds counts and provider diagnostics. Its HTTP 200 during empty
  startup means diagnostics are available, **not** that the index is ready.
  Storage or configured account failures return 503. Check `ready` for traffic,
  and require `ok` for a healthy rollout. Do not bypass the schema guard: keep
  the compatible build serving and correct the configuration or build.
  `release.version` is the package version and `release.assets` is the public
  static-asset hash also used in script URLs. Compare them with a local build to
  tell whether the hosted UI matches `main`; they carry no commit or deploy data.

### Release gate

HTTP 200, `ok: true` or a matching version string does not prove that a host,
or the Vercel proxy in front of it, serves a given build. From the checkout or
installed package you intend to ship, run:

```sh
ghostless release-check https://getghostless.vercel.app
```

The check is read-only: it never signs in, sends cookies, writes, scans or
follows redirects. It compares `release` in `/healthz` and the script signature
in `/` with the local package, then fetches every packaged script and stylesheet
(including the local PDF reader) and compares the served bytes. It also runs one
guest search (`/api/jobs`). Exit codes: `0` match and ready; `1` stale (a
different build is serving); `2` invalid (release evidence is missing or
malformed, an unexpected response, a redirect or an unreachable host); `3` this
build is serving but `/healthz` is not 200, `ready` is false or the guest search
fails. A degraded host that is still ready prints a warning and exits `0`. Use
`--json` for automation. The check does not compare data, crawl freshness,
schedules or Workspace; review `/healthz` for those. A host that predates
release reporting fails as invalid. Count a hosted change as shipped only after
this command exits `0` against the public URL.

Both reports distinguish `warming`, `unavailable`, `healthy`, `refreshing` and
`degraded`. With a usable last snapshot, failed checks, missing history, an
unknown or unsynchronized revision, or stale evidence keep `ready: true` but
set `ok: false`. Inspect `issues` and `refreshing`; do not evict the last good
replica. `index_state` remains the legacy row-availability indicator.
Freshness requires both `indexing.inventory.last_successful_check_at` and a
successful complete source check covering active listings. Neither an attempt
nor a local rebuild resets age. Missing or future timestamps are unknown;
the stale threshold is two refresh intervals (12 hours by default, 10 minutes
minimum, 72 hours maximum). Verify recovery on the next synchronized refresh.
`warnings` lists source failures separately from `launch_blockers`. One failed
board can leave a usable, synchronized inventory degraded; it never counts as
a successful source check. Compare `indexing.inventory.revision` across
replicas, not the local crawl counters or the time a snapshot was reloaded.

## Hosted live routing

`PUBLIC_BASE_URL` sets the canonical HTTP(S) base URL for HTML, social previews, badges,
guest alerts, RSS, JSON-LD and the sitemap. It falls back to `SAAS_PUBLIC_ORIGIN`, then
the built-in public origin.
Trailing slashes are removed; invalid URLs, non-HTTP(S) schemes, credentials,
queries, and fragments raise a configuration error. Set this on the backend to
the single preferred public origin, not separately to each mirror. Optional
`GOOGLE_SITE_VERIFICATION` adds an HTML-escaped Google verification meta tag.
The sitemap's `lastmod` is the current UTC rendering date for these dynamic pages,
not the last successful ATS crawl or a job publication date.

`vercel.json` removes a trailing slash on public navigation pages, company
profiles and regional job hubs with a same-origin 308, retaining query strings.
The redirects do not apply to APIs, sign-in, static assets or arbitrary paths.
The proxy rewrites `/` and nested paths (including APIs, RSS and CSV)
to the persistent Azure index configured in `vercel.json`.
The Azure hop is a rewrite, not a redirect: browser-local searches, tracker and resume remain
on the visitor's Vercel origin. Existing Vercel browser data is not migrated to or
deleted from another origin. An upstream failure stays a failure; no demo jobs or
serverless cold-start crawl substitute for the live index. Deploy the backend changes
to Azure as well as the routing configuration to Vercel.

Set both origin variables to the same public host and register its `/auth/callback` with the identity provider. Login first redirects alternate hosts to `SAAS_PUBLIC_ORIGIN` so the login cookie and callback share a host. The proxy must replace untrusted forwarded host headers. Vercel excludes `api/` from deployment; the standalone
serverless entrypoint disables its scheduler and defaults to an empty live-mode
database if invoked directly, not a synthetic sandbox. Explicit `JOBOS_DEMO=1`
still enables synthetic demo mode when `JOBOS_LIVE_INDEX=1` is not set; the local
`ghostless demo` command is unchanged. The Vercel public rewrite always targets live
Azure regardless of serverless environment flags.

## Refresh policy

With `JOBOS_LIVE_INDEX=1`, the scheduler attempts a refresh every six hours by
default. Concurrency is bounded. The public ATS allowlist is restricted to
`boards-api.greenhouse.io`, `api.ashbyhq.com`, `api.lever.co`,
`api.smartrecruiters.com` and curated Workday CXS tenants. Guest saved roles,
applied status, notes and résumé text stay in the browser.

Startup registers companies but never fabricates listings. Known legacy seed
URLs (`ghostless_seed` query markers and `https://example.com/demo-jobs/` URLs)
remain stored, but are excluded from normal searches, feeds, exports, public
counts, company inventory, Ghost Index and MCP results. Counts use visible
job rows, not cached company totals. Only explicit demo mode (`JOBOS_DEMO=1`
without live mode) exposes examples. Live mode wins if both flags are set.

Public ATS refreshes make up to three attempts for timeouts, rate limits and
server errors. Backoff includes jitter and respects `Retry-After` up to five seconds.
Three consecutively exhausted transient failures pause that provider or Workday cluster
for 60 seconds. In `/healthz`, use `indexing.inventory.coverage` for the committed
counts across all boards. `indexing.by_ats` describes the indicated `scope` (a sweep,
selection, catch-up or restored snapshot). `boards_err` now counts **attempted**
errors only. Do not subtract `skipped`. A failed, skipped or link-only source leaves
earlier openings unconfirmed. Only a complete successful feed can close unseen listings.
Coursera is listed with its official careers link, not an automated provider request.

The elected writer records cooldowns immediately, independently of publication. After
the pauses expire it can reserve one catch-up of up to 12 skipped boards, oldest
attempts first, one at a time, if more than 15 minutes remain before the next sweep.
It never retries an already attempted rejection in that batch. Another challenge,
cancellation or handoff cannot rearm the batch. Remaining skips wait for the next
normal sweep. The catch-up neither postpones that sweep nor starts a delivery job.
`JOBOS_DISABLE_SCHEDULER=1` suppresses both kinds of scheduled checks.

### SmartRecruiters and Workday coverage

SmartRecruiters is read in pages of 100 up to 1,000 postings per board.
The 35 Workday boards use up to 120 global postings plus 40 from exact India
facets per board, deduplicated by requisition. Each Workday cluster runs one
request at a time. The container installs `curl-cffi` via `requirements-saas.txt`;
guest installs use HTTPX when it is absent. Both transports pin vetted public
addresses and reject redirects. A challenge pauses that cluster for 15 minutes,
including across restarts, not the others. The next scheduled scan tries the oldest
attempts first within each cluster, with never-attempted boards first.
Within one scan, a Workday retry resumes at the interrupted page, not page one.
The budget remains at most three 20-second attempts per board, not per page.
Only fully validated pages contribute observations; a resumed window never closes
unseen jobs. In operator logs, `Workday board=` records the catalog tenant,
`outcome=retry` or `outcome=terminal`, attempt number, global/India window,
offset, stage, reason, distinct validated count and numeric HTTP status when available,
not response text or URLs.
`timeout` is an attempt timeout; `request_timeout` is a transport timeout.
Validation reasons distinguish `invalid_total`, `changed_total`, `invalid_offset`,
`invalid_count`, `invalid_path`, `invalid_title` and `unexpected_encoding`.
Other invalid input is classified by stage, without recording the rejected value.
Count only terminal records as exhausted checks. A terminal error may leave
usable observations from earlier pages; see the [coverage rules](https://github.com/hkedia08/ghostless/blob/main/docs/data-dictionary.md).
`30+d` is a lower bound, never an inferred publication date.
The report excludes incomplete and failed checks from company rankings and
platform comparisons. Company and region cards and public RSS collapse duplicate
titles at the same company and location before applying display limits.
See the [data dictionary](https://github.com/hkedia08/ghostless/blob/main/docs/data-dictionary.md) for scope and evidence definitions.

## Private reports

### Review proposed boards

`/companies` and `/check` accept a company name or HTTPS careers link. Only
constructed endpoints on the four public ATS hosts are checked. No submitted
page is fetched; Workday is catalog-only, not probed on demand. Results are candidates, not proof of
employer identity. Votes are deduplicated daily and previews cached for 24 hours.
Review the employer, slug and official careers page before manually promoting an
export. Requests do not modify `feeds/public_index.json`.

```sh
ghostless metrics-report --days 14 --json
ghostless requests-report --top 25
ghostless requests-report --top 25 --export-catalog-json
```

These commands read the configured, migrated storage without creating it. With
no database overrides, both use `ghostless_history.db` in the system temporary
directory alongside the default `ghostless live` index, even after the server stops.
For a custom index, give the report process the same `JOBOS_DB_PATH` or history
database configuration as the server. Use persistent storage for durable reports.

To enable the corresponding private HTTP reports, set `GHOSTLESS_ADMIN_TOKEN` to a random secret of at least
32 characters and send it only as an `Authorization: Bearer` header over HTTPS.
`GET /api/admin/metrics?days=14` (1–90 days) and `GET /api/admin/company-requests`
return 404 if the token is missing or shorter than 32 characters. Both endpoints
share a limit of 10 requests per minute per IP per process, including authorized
requests. Never put a token in a URL. Restrict access to operators.

### Daily rollups

`metrics-report` and the private metrics endpoint read persisted, cookieless
daily rollups, flushed every 20 seconds. The window includes today (partial)
in UTC. JSON `coverage.by_metric` uses `daily_series` keys and shows the first,
last and number of days **with events** inside that window, not collection
start dates or proof of uninterrupted coverage. Absent days and zero totals may
mean no data: instrumentation starts differ, caches bypass the app, filters miss
some automation and pending batches can be lost. Never backfill or add the
older, cumulative `/api/stats/live` event counters to these totals.
`moat_health` and `top_company_requests` are not windowed. `last_crawl_at` is
the latest board check attempt, not successful publication or proof of freshness.

- `daily_visitor_buckets_sum` (legacy alias `unique_visitors_sum`) adds each
  day's approximate network/browser buckets. A shared bucket can merge visitors;
  one person can count repeatedly. Keys rotate at UTC midnight and hashes are
  retained for today and yesterday only. These are **not unique people**.
- `searches` counts first-page `/api/jobs` requests with nonblank `q`, including
  repeat reads, not empty-query filters or later pages. The older `searches`
  counter also includes later pages and accepted `search` pings. Only fixed
  categories appear in top searches, for at most 30 days; no raw queries or
  network addresses are stored in analytics.
- `filter_search_events` counts accepted pings for explicit Openings submits
  and selected filter controls, including quick filters. Typing can trigger
  searches without pings; a filter can ping without a query. Do not add these
  counts. `saved_search_events` counts pings after saving a new browser-local
  search, not guest tracker saves, current saved items or [opt-in Workspace
  activity](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md). Neither counter includes historical pings from
  before it joined the daily rollups.
- Only same-event outcomes support percentages: `zero_result_rate_pct` for
  searches and `company_request_found_pct` for requests returning `found`
  (including cached outcomes). No denominator means `null`. The legacy
  `funnel_conversion_pct` keys for visitor-to-search, search-to-Apply and alert
  confirmation are now `null`; `company_request_probe_hit_rate` remains an alias
  for the found share, not a measure of fresh probes. No journeys are linked,
  so these totals cannot measure conversion or retention.

### HTTP errors

For HTTP failures, search the application logs for `http_errors`. Each process
emits one warning per nonempty status (404, 405 or any 5xx) every 20 seconds
and on graceful shutdown, even without a history database. Sum **count**, not
log lines, across replicas. For example, `http_errors status=404 count=3 families={"company_detail":1,"unmatched":2}`
separates a matched company route from requests without a route. Other fixed
families include `static`, `unmatched_api`, `receipt`, `auth_disabled`,
`admin_disabled` and `feature_disabled`. These counters contain no request
values or visitor classifications. They cannot explain past traffic, responses
served upstream, or visits to external job sites. An abrupt stop loses the pending batch.

### Application links and alerts

`direct_apply_clicks` counts accepted employer listing link pings, **not** completed
applications or confirmed visits. `direct_apply_by_surface` groups them by the
reported surface. Openings, company pages, regional job hubs,
internships and receipts use the same counter. Regional hubs use the existing
`unknown` surface. Middle-clicks now count alongside primary clicks and Enter;
earlier totals omit them. Context-menu opens, disabled JavaScript, blocked or
failed requests and bot filtering can leave navigations uncounted.

`alert_requested` counts successful sends of guest confirmation emails, not
every form submission or `202` response. `alert_confirmed` counts the first
successful confirmation POST, never a link preview. These events can fall on
different UTC days and neither measures currently active subscriptions. Compare
like windows: the older `applies` and `alert_subscribes` counters can cover
different dates from the daily reports.
