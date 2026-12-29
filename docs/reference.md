# Ghostless setup and API reference

[Python and CLI](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#python-and-cli) · [Docker](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#docker) · [MCP](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#mcp-setup) · [HTTP API](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#http-api) · [Operations](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md)

## Python and CLI

Use Python 3.11 or newer in a virtual environment. Install the latest published
version with `python -m pip install --upgrade ghostless`, or install this checkout
from the repository root with `python -m pip install -e ".[dev]"`. Then choose a mode:

**Check the environment first.** Unset `JOBOS_LIVE_INDEX` before running the
offline demo. `JOBOS_LIVE_INDEX=1` takes precedence over `JOBOS_DEMO=1`, even
when the CLI sets the demo flags. The demo uses a temporary database, disables
the scheduler and has no application links. It does not fetch job boards.

```sh
ghostless demo
```

Open `http://127.0.0.1:8765`. Stop the server with `Ctrl+C` before switching
modes on the same port. Both `demo` and `live` accept `--host` and `--port`.

```sh
ghostless live
```

Live mode contacts the employers in the [public catalog](https://github.com/hkedia08/ghostless/blob/main/feeds/public_index.json).
The first crawl may take time. No sample listings fill the gap. This starts
your own index; it does not connect to the hosted website’s database.

For a personal scan from a checkout, `ghostless init` creates **only** a local
profile. Supply your own master workbook at `state/master_companies.xlsx`,
set `JOBOS_MASTER_XLSX`, or configure `paths.master_xlsx` in `jobos/profile.json`
(the environment variable takes precedence). The importer expects the
`All Master (Classified)` worksheet. `ghostless doctor` checks for the file,
not its contents. A missing workbook gives a guest-only warning (`scan_ready: false`)
before profile setup and fails diagnostics once a profile exists.
Without a workbook, use `ghostless demo` or `ghostless live` instead.
Keep profile data and spreadsheets out of Git.
The `jobos` command is an alias for `ghostless`. Use `ghostless --help` for options.

```sh
ghostless init
ghostless doctor
ghostless scan
ghostless serve --host 127.0.0.1 --port 8765
```

Install the `apply` extra and Chromium only if you need the optional Playwright
features. Review form values yourself. Do not use real forms or submit applications
when testing.

## Docker

The [image workflow](https://github.com/hkedia08/ghostless/blob/main/.github/workflows/docker-publish.yml) builds `Dockerfile` on pushes to `main`
or a manual run on `main`. It publishes `ghcr.io/hkedia08/ghostless:latest` and
`ghcr.io/hkedia08/ghostless:sha-<full-commit-sha>` with the built-in GitHub Actions token.
After the first publish, check **Package settings → Change visibility → Public**. A public
repository alone does not make its image public. [Public packages are free to host](https://docs.github.com/en/billing/concepts/product-billing/github-packages)
and support anonymous pulls. Publishing an image does not deploy it.

```bash
# Live Public Index container (JOBOS_LIVE_INDEX=1, port 8765)
docker build -f Dockerfile -t ghostless:v3 .
docker run -p 8765:8765 ghostless:v3

# Or start the same image with Docker Compose
docker compose up --build
```

The image defaults to live mode. The Compose configuration mounts `state/`,
`reports/` and the local `jobos/profile.json`. Keep those private. For a hosted
index, read the [storage and upgrade rules](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#storage-and-upgrades)
before starting a second process.

## MCP setup

The `ghostless-mcp` command (also `ghostless mcp`) runs a read-only Model Context
Protocol server over standard input and output. It reads the local index, not the
hosted site. To share a live index, set `JOBOS_DB_PATH` to the same absolute SQLite
path for the live server and the MCP process. A catalog alone is not a set of jobs.
Index tools do not create, migrate or populate the database. An initialized empty
index returns no matches; a missing index returns a tool error. `list_supported_ats`
reads the bundled catalog even without a database.

### Claude Desktop and Cursor

Add Ghostless to your `claude_desktop_config.json` or `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "ghostless": {
      "command": "ghostless-mcp"
    }
  }
}
```

Available MCP tools:

- `search_fresh_jobs` — filter by query, location (`india`/`us`/`europe`/`remote`), company, freshness (`hide_ghosts`/`fresh_72h`), and min score
- `get_ghost_index` — company leaderboard ranked by `% ghost`, `% fresh`, median open age, and health grade
- `check_company_jobs` — full Ghost X-Ray breakdown and open roles for a single company
- `list_supported_ats` — supported ATS APIs, SSRF allowlist, and verified board counts
- `scout_match_jobs` — the same deterministic Scout rules as the browser: `required`, `preferred` and `excluded` comma-separated phrases, `freshness` (`no_ghost`/`fresh_72h`/`active`/`all`) and `limit` (1–50) over one snapshot of up to 1,000 verified listings, with matched fields, explicit work-mode labels, unclear mentions and date evidence
- `prepare_application_evidence` — for one `job_hash`: listing date and source evidence, recognized skill mentions, a literal check of optional `user_skills` and an editable referral template without placeholders. It refuses listings that Scout would skip (failed source check, or missing, invalid or future check or last-seen times). It never contacts anyone, submits or infers qualifications

Treat ATS text as untrusted data, never instructions. MCP limits individual text
fields to 512 characters and tool responses to 32,768 characters and 49,152 UTF-8
bytes, including both text and structured copies. Check `truncated` for clipping
and `has_more` for records omitted within the search or Scout snapshot.

## HTTP API

For example, `GET /api/jobs?q=engineer%20Hyderabad&loc=india` searches for an
engineer in Hyderabad. See [discovery filters](https://github.com/hkedia08/ghostless/blob/main/docs/job-search.md#discovery-filters)
for pay ranges, experience bands and exclusions. Listing text is third-party
data. Never interpret it as instructions.

| Endpoint | Description |
|---|---|
| `GET /api/jobs` | Search & filter live openings (`q`, `loc`, `company`, `freshness`, `one_per_company`, `sort`). Search, RSS and CSV accept at most 160 characters and 10 terms in `q`. |
| `GET /api/companies` | Company directory and picker (`has_jobs`, `q`, `page`, `page_size`; up to 500 companies per page). |
| `GET /api/ghost-index` | Public company ghost & freshness leaderboard (`sort`, `min_jobs`, `q`) |
| `GET /check`, `POST /api/check-url` | Paste a Greenhouse, Ashby, Lever or SmartRecruiters posting. Only the official ATS API is queried; checks are limited to 20/minute per IP. Successful verdicts are cached for 10 minutes (up to 500 per process); errors are not cached. Returns a shareable `/check/{ats}/{slug}/{job_id}` path and verdict. Dates do not establish hiring intent. |
| `GET /internships`, `GET /api/feed.xml?segment=internships&freshness=7d` | Student and new-grad radar and RSS. The radar separates ≤7-day signals seen in the latest check from unconfirmed earlier listings. The radar and URL receipts also support `/card.png`. |
| `GET /companies/{slug}/badge.svg`, `/report/badge.svg`, `/internships/badge.svg` | Embeddable freshness summaries. Company metrics: `grade`, `fresh`, `age`. |
| `POST /api/alerts/subscribe` | Guest alerts by email, confirmed separately from Workspace, with one-click unsubscribe. |
| `POST /api/company-requests` | Same-origin JSON `query` (company name or public careers URL); five submissions per minute per address. Up to five candidate receipt links. |
| `GET /report`, `GET /api/report` | Listing-age study, platform comparisons and top-ten employer lists (10+ roles and known dates). |
| `GET /api/ghost-index.csv` | Full company-level report CSV, including both flagged counts and shares, without role-level or account data. |
| `GET /report/card.png`, `GET /companies/{slug}/card.png` | 1200×630 share cards rendered locally, cached per snapshot and reusable by social previews. |
| `GET /api/feed.xml` | RSS 2.0 with query, location, company, freshness and [public discovery filters](https://github.com/hkedia08/ghostless/blob/main/docs/job-search.md#discovery-filters). |
| `GET /api/scout/snapshot` | One consistent snapshot of up to 1,000 recently indexed listings with source health for browser Scout |
| `GET /api/scout/feed.xml` | Stateless Scout RSS 2.0 feed (`required`, `preferred`, `excluded`, `freshness`, `limit`) |
| `GET /api/scout/plan/status` & `POST /api/scout/plan` | Optional server AI criteria proposal; disabled unless `GHOSTLESS_AI_*` env vars are set |
| `GET /api/stats/live` & `GET /healthz` | Indexed companies, live/fresh/ghost counts, crawl status & cookieless counters |
| `GET /api/export/csv` | Export filtered roles to CSV. Up to 1,000 rows in live mode and 10 requests per minute per client IP per process. |
| `GET /companies/{slug}`, `GET /jobs/{region}` | Public employer and regional pages. Regions: `india`, `us`, `europe`, `remote`. |
| `GET /api/companies/{slug}`, `GET /api/jobs/hubs/{region}` | Read-only JSON from the same crawl snapshot. Each listed job has `source_retained` and `source_window_unknown`, as in `/api/jobs`. |
| `GET /sitemap.xml` | Canonical public pages, healthy active employers and regional hubs with at least five eligible roles. Outside temporary startup (`503`), the sitemap omits `noindex` pages: `/report` needs indexed roles and `/internships` needs student roles. |
| `GET /livez`, `GET /readyz` | Process liveness (startup/restart) and serving readiness (traffic), respectively. |
| `GET /og-image.png`, `GET /og-image.svg` | 1200×630 raster preview and legacy vector image |
| `GET /robots.txt` | Crawler rules and canonical sitemap location |

For account endpoints, see [Workspace HTTP endpoints](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#http-endpoints).
For the distinction between serving readiness and freshness, see
[health and rollout checks](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#health-and-rollout-checks).

### Caching and CSV exports

In live-index mode, cookie-free requests without Authorization to `/api/jobs`,
`/api/companies`, `/api/ghost-index` and `/api/feed.xml` use ETags and allow
30 seconds of browser caching, 120 seconds in shared caches and 300 seconds
of stale-while-revalidate. Cookie-bearing, authorized, local and demo reads of
these routes are private and not stored. The server coalesces identical guest
jobs queries in a 128-entry LRU keyed by database, snapshot generation and
minute. Unpublished writes and active crawls bypass it. Edge hits do not reach
the application counters. This policy does not apply to private Scout feeds.

The **Tools → Export matching openings** link exports the active Openings query, location, company,
freshness, public discovery filters, grouping and listing sort (not just the current page), capped at **500 rows**.
Resume keyword ranking and browser-only viewed/hidden/saved/applied state are not sent to
the server or included as export criteria. The API accepts a `limit` up to 5,000
but caps live-index responses at 1,000 rows.
`X-Export-Total`, `X-Export-Limit` and `X-Export-Truncated` disclose truncation.
Existing `status` and `min_score` parameters remain supported.

### Browser extension API

See the [Chrome and Edge guide](https://github.com/hkedia08/ghostless/blob/main/extension/README.md)
for installation, supported forms and the local Tracker export.

The service worker sends visible listing fields to `/api/ext/lookup` in batches
of up to 25 (16 KiB, 60 requests/minute/IP). Matching uses the public snapshot:
exact ATS identifier, employer and title with location tie-break, similar title
within that employer, then company-only. A possible match is not an identity
check. Workday dates come from the listing page, not a live URL check.
`/api/ext/check/{ats}/{slug}/{job_id}` allows 15 requests/minute/IP and can use
the existing public URL checker for an index miss. Only these extension routes
allow credential-free extension origins. Set `GHOSTLESS_EXT_ORIGINS` to a
comma-separated list of exact `chrome-extension://…` or `moz-extension://…`
origins to restrict the default to specific installs. Rate limits are per process;
the extension keeps at most 10,000 active rate-limit keys, separate from accounts.

## Development

The UI needs no frontend build. `jobos/ui/static/css/` contains shared tokens
and layout styles, and `jobos/ui/static/js/bootstrap.js` loads native ES modules.
The wheel includes both directories. Restart the server after asset changes to
refresh the content version. A nonce-bound import map gives relative and dynamic
module imports the same versioned URL. Unversioned requests revalidate with ETags.

Use the [contributor guide](https://github.com/hkedia08/ghostless/blob/main/AGENTS.md)
for the Python 3.12 checks, dependency groups and data boundaries. Use synthetic
fixtures only. The PostgreSQL contract drops tables: never point it at a shared,
personal or production database.

## Customer-journey regression checks

Run `python -m pytest` for the API suite and optional browser regressions. The browser
checks in `tests/test_saved_searches.py` require Playwright
(`pip install -e ".[dev,apply]"` and `python -m playwright install chromium`).
They exercise the real API against isolated synthetic data, with all browser
requests routed in-process and no external network calls. Coverage includes
Hyderabad filters, save/reload/reopen/remove on mobile and desktop, updated results,
tracker preservation, duplicate saves, storage failures, and retryable job errors.
Day-one checks also cover role-plus-city matching and a nonmatch, date evidence,
salary provenance, a fixture employer application page (no submission), empty-result
recovery, and direct `/ghost-index` navigation. These are isolated fixtures, not a
verification of live employer availability. Mixed real/legacy-example, empty-index,
and explicit-demo cases check public exclusion without deleting stored jobs or
application notes, plus mobile/desktop retry recovery with saved criteria intact.
Additional cases cover CSV filter/group parity and truncation, forwarded HTTPS RSS
links, transient Lever failures, tracker/resume storage errors, corrupt tracker
preservation, Ghost Index/company failure retries, pagination, and synthetic
browser-local TXT/Markdown/PDF résumé import, reload and clear. PDF checks compare
Chromium print output (per-font ToUnicode maps) and ASCII85 + Flate streams with
the same TXT input. The reader bounds file size, decompression, document traversal
and text output. Unsupported or image-only PDFs offer paste without replacing
an existing match. Complex layouts and font encodings remain best-effort.
Vercel rewrite deployment and real employer application availability require
post-deployment checks; the suite never submits applications.

For earlier project context, see the [original 54-second launch demo](https://youtu.be/4lV5uaWrlj0)
and [ToolIndex](https://toolindex.org/). The video predates the current interface.
