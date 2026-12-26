# Ghostless 3.3.0 — Search employer job boards without signing in

[![Employer boards](https://img.shields.io/badge/catalog-314%20ATS%20boards-0a84ff.svg)](https://github.com/hkedia08/ghostless/blob/main/feeds/public_index.json)
[![Live Freshness Report](https://getghostless.vercel.app/report/badge.svg)](https://getghostless.vercel.app/report)
[![PyPI](https://img.shields.io/pypi/v/ghostless.svg)](https://pypi.org/project/ghostless/)
[![License: MIT](https://img.shields.io/badge/license-MIT-30d158.svg)](https://github.com/hkedia08/ghostless/blob/main/LICENSE)

**New job or just an update?** Ghostless reads listings directly from 314 employer boards across Greenhouse, Ashby, Lever, SmartRecruiters and Workday. Ghost X-Ray separates the employer’s posting and update dates from when Ghostless first saw the listing and last verified it in the feed. Coverage depends on successful refreshes. Dates alone cannot prove active hiring or a ghost job.

**In 3.3.0 (Journey)**, filter by experience and disclosed pay, compare résumé keywords locally, and track interviews, follow-ups and offers in your browser. No résumé is required to search. **Direct Apply** opens the employer’s listing; Ghostless never submits applications.

**[Search the hosted site](https://getghostless.vercel.app)** without installing anything, or **[install Ghostless from PyPI](https://pypi.org/project/ghostless/)**. The site is deployed separately and may differ from the package. PyPI shows the latest published version.

![Ghostless 3.3.0 Discover in dark mode, with filtered job listings beside the selected role’s Ghost X-Ray history](https://raw.githubusercontent.com/hkedia08/ghostless/main/docs/assets/ghostless-discover-3.3.0.jpg)

*The jobs, dates and pay in this screenshot are illustrative, not verified openings or compensation.*

[Check a job URL](https://getghostless.vercel.app/check) · [Internships Radar](https://getghostless.vercel.app/internships) · [Live Report](https://getghostless.vercel.app/report) · [Pricing](https://getghostless.vercel.app/pricing) · [Privacy](https://getghostless.vercel.app/privacy) · [Terms](https://getghostless.vercel.app/terms)

---

## Why Ghostless v3?

Browse the [company directory](https://getghostless.vercel.app/companies)
or [regional job hubs](https://getghostless.vercel.app/jobs)
without JavaScript. Open a company or region in search, subscribe via RSS, or prefill Career Scout.
The guest Scout reviews up to 1,000 recent listings. Saved Workspace Scouts check the full visible index.

**Discover** opens search and the listing inspector. **Matches** groups Career Scout
and local résumé matching. **Tracker** holds your applications in this browser.
**Insights** opens the Ghost Index and links to the report. **Profile** brings
together appearance, saved searches, alerts and optional Workspace settings.
Check URL, Internships, company search and filtered exports are under **Tools**.

**Sync across devices.** When [OIDC customer accounts](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md) are enabled, save Scouts and track roles and notes in your Workspace. If two devices edit the same role, you choose which version to keep. Opt in to background checks for new matches in your inbox, and separately to transactional email digests via Azure Communication Services (ACS), Resend or SMTP.

**Run Ghostless as a standalone service.** Hosted accounts use a dedicated PostgreSQL 16 database. Ghostless serves a Content Security Policy (CSP) and sends HSTS over HTTPS. [Free and Pro tiers](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#plans-and-billing) support Stripe, Razorpay or Paddle. **Billing is off unless configured.** Filtered RSS feeds and the MCP server work without an account.

[![Optional OIDC accounts](https://img.shields.io/badge/OIDC-optional%20accounts-215bd7.svg)](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-336791.svg)](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#configuration)
[![HSTS and CSP](https://img.shields.io/badge/security-HSTS%20%2B%20CSP-23734b.svg)](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#custom-domain-and-branded-entra-external-id)
[![Watch 54s Launch Demo](https://img.shields.io/badge/YouTube-54s%20Launch%20Demo-ff0000.svg)](https://youtu.be/4lV5uaWrlj0)
[![Listed in ToolIndex](https://toolindex.org/badges/toolindex.svg)](https://toolindex.org/)

---

## Core v3 Features

1. **Live Public Index (`JOBOS_LIVE_INDEX=1`)** — Attempts to crawl the public ATS catalog every 6 hours with bounded concurrency and a strict SSRF allowlist (`boards-api.greenhouse.io`, `api.ashbyhq.com`, `api.lever.co`, `api.smartrecruiters.com` and curated Workday CXS tenants). Saved roles, applied status, notes, and resume text stay in your browser in live-index mode. Startup registers companies but never fabricates listings. Known legacy seed URLs (`ghostless_seed` query markers and `https://example.com/demo-jobs/` URLs) remain stored, but are excluded from normal searches, feeds, exports, public counts, company inventory, Ghost Index and MCP results. Counts use visible job rows, not cached company totals. Only explicit demo mode (`JOBOS_DEMO=1` without live mode) exposes illustrative examples; live mode takes precedence if both flags are set.
2. **Ghost X-Ray & Public Ghost Index** — Tracks `first_published_at`, `updated_at`, `first_seen_at`, `repost_count`, and `days_open`:
   - **`FRESH`** (`<=3d` open, 0 reposts)
   - **`ACTIVE`** (`4–21d`)
   - **`AGING`** (`22–45d`)
   - **`GHOST`** (older than 45 days or updated at least 21 days after publication)
   - **`UNKNOWN`** (no usable ATS date). An update can supply an age signal, but first indexing is not a publication date. Undated roles do not contribute to fresh counts or the median. These heuristics cannot confirm hiring or prove a repost.
   - The Ghost Index grades listing dates, not employers. Its score is `90 − 0.7 × older/flagged % + 0.9 × min(recent %, 30) − 0.35 × max(median days − 14, 0)`. Recent means up to seven days and not flagged. A+ requires 92 points and at most 5% flagged, A requires 82 and at most 15%, then B/C/D require 68/52/35. Lower scores receive F; no dated jobs yields N/A.
   - `/ghost-index` starts at **10+ roles**. Change the minimum to see smaller feeds. The spotlights compare employers with at least 10 roles in the filtered results. Company names open their listing pages. **Fresh roles** filters to the three-day tier; **Roles ≤7d** can include Active listings. Use **Copy Shareable Ghost Report** to share the comparison.
   - Company pages distinguish publication dates, updates and Workday ages as reported when each listing was seen. A failed or partial check is not a new posting. **Free email alerts** require confirmation and use verified publication times within 72 hours, not the whole-day Fresh count.
   - **Report** (`/report`) compares all active public feeds from the latest published crawl snapshot. Flagged listings fall into two non-overlapping groups: **open >45 days** (even if updated) and **refreshed at ≤45 days** (update at least 21 days after publication). Both percentages use all indexed listings in the group, including undated roles. An edit or an evergreen posting is not evidence of a fake job. The study and downloads work without JavaScript; copying a summary is optional.
3. **Browser-local résumé matching** — Choose **Match Resume** and drop `.pdf`, `.md` or `.txt`, paste text or build a draft from your own examples. Keyword points explain the order of the loaded roles, not a hiring probability. Open **Explain & prepare** to see shared words, skill terms and the number of listings compared. Only subscribing to a skill alert sends the displayed skills and your address.
4. **One-Click Referrer Finder & Custom RSS Alerts** — Non-example cards link to the employer's ATS listing; **More actions** includes a targeted LinkedIn people search for engineers/recruiters at that company & city, plus applied/hidden status. Confirm availability and compensation on the employer's page. Copy the filtered RSS feed from **Tools**, or subscribe via `/api/feed.xml?q=...&loc=india&freshness=no_ghost`.
5. **Ghostless MCP Server (`ghostless-mcp`)** — Give your AI assistant read-only access to openings and listing date signals.
6. **Browser-local saved searches** — **Save this search** remembers the criteria, including exclusions, local hiding choices and any selected indexing cutoff. **Reopen** fetches current results from page one. It does not save a résumé or the IDs of viewed roles with the search, start alerts or sync to an account. Identical searches are not duplicated. Removing a search leaves tracked roles alone. Storage failures are shown without claiming a save; an unavailable index can be retried without losing the filters.

---

## Discovery filters

Open **Filters** in Discover. The same public criteria work on `/api/jobs`,
`/api/export/csv` and `/api/feed.xml`:

| Filter | What counts |
| --- | --- |
| `experience` | `0-2`, `2-4`, `4-6` or `6+` (`6%2B` in a URL). The lower endpoint of a stated minimum determines the band. Two years starts `2-4`. Seniority and preferred-only experience do not establish a minimum. |
| `salary_currency`, `salary_min`, `salary_max` | Choose `USD`, `INR`, `EUR` or `GBP` and at least one whole annual amount in that currency. Disclosed pay must overlap your range, including endpoints. No currency conversion, estimates or added bonus/equity values. |
| `exclude_companies`, `exclude_keywords`, `exclude_industries` | Case-insensitive literal matches against employer name, title or available description snippet, and catalog domain respectively. Use up to 10 comma-separated terms per field, 80 characters each and 400 total per field. |
| `indexed_after` | A UTC timestamp. Only listing IDs first seen by Ghostless strictly after it qualify. This is **not** an employer posting date. Saving a search fixes the cutoff rather than moving it on each visit. |

For example, `?experience=2-4&salary_min=81000&salary_max=87000&salary_currency=USD`
includes a listing requiring 2+ years with pay of USD 81,000–87,000 per year.
When evidence is absent or unclear, a strict filter can miss a good role.
Ashby and Lever use only fields already in the listing response. Snippets are
bounded to 480 characters and can include selected requirements after the intro.
Review the full employer listing before relying on a summary.

**Hide viewed**, **Hide saved** and **Hide applied** act on the current page
after the public search. The public count and pager remain available, even when
all rows on a page are hidden. The browser keeps the last 500 opened role IDs
and a visit timestamp. A new view takes effect on the next refresh. A selected
cutoff is a public filter; viewed IDs and tracker state are not. RSS and CSV
do not apply local hiding. Guest email alerts cannot reproduce advanced
filters: use a saved search or filtered RSS instead.

## Private applications and résumé versions

In the live index, use **Save** for a role, then change its stage in **Tracker**:
Saved, Applied, Interviewing, Offer, Accepted or Rejected. Hidden roles can be
restored. Only an explicit Applied milestone counts as an application, including
after a later stage change. The interview figure counts recorded transitions
among non-hidden roles, not inferred steps or employer response rates.

Use **Notes & details** for interview rounds, contacts, a checklist, follow-up
dates and offers. Due dates appear here only; no notifications are sent. Compare
offers by currency. Missing amounts stay unknown, and a signing bonus is separate
from annual compensation. Duplicate warnings ask you to check the posting ID.

Choosing a résumé file or scoring text saves the active text, not the original file.
Save a named copy separately, then link it to a job from the preparation checklist.
Loading a copy edits the draft; it does not rescore until you choose to. **Clear Resume**
clears the active text, not named versions. Delete those separately. Anyone sharing
this browser profile can read local data. Signing in does not sync or import it.

## Career scout (live index)

Open **Matches** or select **Career scout** beside the Openings count. Write a plain-English goal, select words and add them to **required**, **preferred** or **excluded**, or enter comma-separated phrases directly. For example, require `engineer, Hyderabad`, prefer `senior, remote` and exclude `intern`. The scratchpad isn't saved. Review the three lists before choosing **Save goal & check**; that action saves the criteria locally on success.

**Suggest criteria on device** is optional and works only when the browser Prompt API (`globalThis.LanguageModel`) reports `available`. It never falls back to the cloud and never downloads a model. Each click can send just the scratchpad (500 characters) to one local model session for one constrained JSON response (2,048 characters, six phrases per list, 20 seconds, cancellable). Scout rejects malformed responses, duplicate terms and phrases not present in the goal as whole words or tokens (`go` isn't taken from `Django`, while `C++`, `C#`, `.NET` and `Node.js` work). A valid proposal can still misunderstand intent. Review and edit it, then choose **Use these criteria** to copy it into the form. This does not save or run a check. If unavailable, select words or fill the fields yourself.

If the browser reports `downloadable` or `downloading`, Scout shows a separate **Set up on-device AI** action and a notice before you start: the browser may download a model of several gigabytes and keep it on this device. Only that click calls `LanguageModel.create` with download-progress monitoring. Setup shows progress, can be cancelled, destroys its session afterward and never sends your goal or suggests criteria. It reports blocked, storage, network and unsupported failures, and leaving Scout cancels it. Checks wait until setup finishes or is cancelled. When ready, choose **Suggest criteria on device** separately. Browsers that report `unavailable`, or lack the API, get no setup action; enter phrases manually.

**Save goal & check** ranks up to 1,000 listings from a single live-index snapshot in your browser. All required phrases and no excluded phrase may appear across title, company, location and department. Standalone work-mode terms such as `remote` count only explicit labels in the listing title or location, such as `Remote`, `Remote (US)`, `Remote US`, `Remote India` or `US-Remote`, not the scanner's inferred work mode. Other mentions, such as `Remote Sensing` or `Non-Remote`, don't count and are shown as unclear rather than not found, including for exclusions. A label isn't proof of remote eligibility. Distinct preferred hits rank matches; ties favor most recently indexed roles. Cards show matching fields and date evidence. Ranking uses text rules, not AI. Save and hide use Tracker; undo the last status change before leaving the shortlist.

Recommendations show the explicit preferences they match. Similar roles come from
the loaded results, not a new search. Choose **Prepare application** to inspect the
source excerpts, or paste a fuller description for this drawer only. Explicitly
required and preferred skills are separate from other mentions. Recognized
keywords include known aliases; your comma-separated skills use literal,
case-insensitive terms. A keyword does not prove proficiency or a gap. Compare
your own experience with a stated minimum rather than inferring years from dates.
Editable referral drafts use the listing, never résumé text or assumed experience.
Pasted descriptions, self-checks and drafts clear on close. Only **Copy draft**
writes the message to the clipboard. Ghostless does not contact anyone or apply.

Return to Scout and check again for **Changes only**. The first successful check (or a changed goal) sets a baseline. **Newly indexed** means first observed by this index after the prior snapshot, not newly posted. Older matches absent last time, including those re-entering the window, are shown separately. Failed or unchecked sources and invalid source timestamps are excluded; known IDs still in the window are retained during source failures. Missing feeds can leave gaps. A failed check or storage write does not advance the baseline. Editing immediately clears the previous shortlist. One goal, check time and matching IDs live in this site's localStorage until replaced or forgotten. Scout and Tracker writes require browser Web Locks (HTTPS or localhost); stale Scout tabs must reopen Scout, and conflicting tracker status or note edits don't overwrite changes from another tab. No goal, resume or notes are sent with the Scout request. Guest Scout has no background matching, sync or notification; those are available only with optional accounts (below).

Scout refreshes hidden and saved states across tabs without replacing an open note draft. Re-saving from a current listing refreshes its details while keeping notes. Tracker omits inferred work-mode labels on previously saved cards. Check the employer's listing for work arrangements. For a conflicting note, copy the unsaved draft before reopening the drawer to review the latest saved text. Without Web Locks, normal search remains available but Scout and Tracker cannot write. A first observation in the same second as the previous snapshot may be counted under other changes rather than newly indexed.

### Optional server AI planner

Operators can enable **Suggest with server AI** for browsers without on-device AI by setting `GHOSTLESS_AI_BASE_URL` (an OpenAI-compatible API root such as `https://api.example.com/v1`), `GHOSTLESS_AI_MODEL` and optionally `GHOSTLESS_AI_API_KEY`. Without them, `GET /api/scout/plan/status` reports `{"enabled": false}`, `POST /api/scout/plan` returns 404 and Scout doesn't show the server AI option at all (nor if the status check fails). The base URL must use HTTPS, or HTTP on loopback only; embedded credentials, queries, fragments and private or link-local IP literals are rejected, and redirects aren't followed. On every request the server resolves the provider hostname once and refuses the call if any resolved address is private, link-local (including cloud metadata), shared, reserved, multicast or loopback, or if a loopback name such as `localhost` resolves to anything other than loopback. It then connects only to an address it checked, so a changed DNS answer (DNS rebinding) can't redirect the request. TLS still verifies the certificate for the configured hostname. Environment proxy settings aren't used for this call. Each explicit click sends only the goal (1–500 characters) for one `chat/completions` call with a 15-second timeout, a 64 KB response limit and a 2,048-character content limit. Requests are limited to 5 per minute per client address (behind a proxy, all users may share one address). The server neither stores nor logs goals and returns only proposals that pass the same grounding checks as on-device suggestions; the browser checks them again. Unlike on-device AI, **the goal leaves your device to the configured provider**, whose terms apply; Scout shows the provider host and model, and the intro names the host, before you click. Proposals are never applied, saved or run until you choose **Use these criteria** and then check.

### Scout RSS feed

After a check, **Copy RSS link for these criteria** copies `/api/scout/feed.xml?required=...&preferred=...&excluded=...&freshness=all`, joining phrases with bare commas so any goal Scout accepts fits the feed's limits. Any RSS reader can poll it without an account: each request applies the Scout text rules to the current snapshot (up to 1,000 most recently indexed listings, verified sources only) and returns up to `limit` (1–100, default 25) matches as escaped RSS 2.0. `pubDate` is the validated first-indexed time (not a publication date) and is omitted when that time is missing, invalid or in the future. `required` is mandatory. Each list is limited to 160 characters (also after lowercasing and joining with commas), and control characters that XML can't represent are rejected with 422; such characters in listing text are removed from the feed. Nothing is stored server-side, but criteria are in the URL, so readers, proxies and server access logs can see them. It doesn't track hidden or saved roles or compare against your last check.

### Optional accounts (synced workspace and Scout inbox)

Guest use never needs an account. Operators can enable optional sign-in through OpenID Connect, host-only sessions and a dedicated account database. Signed-in users get saved Scouts, an in-app inbox of new verified matches (on for new accounts, pausable at onboarding), synced tracked roles with private notes and conflict handling, opt-in aggregate usage metrics, feedback, JSON export and confirmed deletion. Signing in never imports guest browser data. Accounts stay disabled unless `SAAS_ENABLED=1` and every `SAAS_*` setting is valid. See [docs/accounts.md](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md) for setup, privacy and limits.

Ghostless serves `/pricing`, `/privacy` and `/terms` without sign-in. Billing (Stripe, Razorpay or Paddle) and Scout email digests (Azure Communication Services, Resend or SMTP) are **off by default**. With billing on, Free includes 3 Scouts and 50 tracked roles; Pro includes 25 and 500, priority JSON export and optional digests. Billing-off installations keep 10 Scouts and 500 roles. See [operator setup](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md) for the custom domain, branded Entra External ID, provider keys, verified webhooks and delivery settings.

The [employer insights preview](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#employer-insights-isolated-preview)
is **off by default** and restricted to a loopback Workspace with synthetic data.
It never mines Tracker or turns on with metrics or email. Each report requires
separate consent. Only closed-month invitation wait bands with at least 10
distinct accounts are shown; they do not estimate hiring or response rates.

## First visit: find, inspect, apply, return

1. **Openings** starts with **1 per company** for variety. Use the quick filters below search to toggle grouping, location or freshness. Typing a query shows all matching roles by default; selecting a company always removes grouping. Open **Filters** for company, location, listing dates and sort. Try `engineer Hyderabad`: results update as you type, and **Search** runs the query immediately. Every whitespace-separated word must match somewhere across title, location, company, domain or department; words do not have to appear together in one field. Bangalore and Bengaluru are treated as the same city. `%` and `_` are literal search characters, not wildcards. No login or resume is needed.
2. Inspect **Date evidence**. Recent means a 0–3 day age signal (calendar-day buckets, not an exact 72-hour guarantee). Older or update flags are reasons to investigate, not proof of stale hiring. Unknown ATS publication dates are not advertised as fresh. **Last seen in employer feed** is the UTC time Ghostless successfully observed that particular listing, not its publication date or a guarantee of hiring. Failed checks retain previous listings and flag availability as unconfirmed; HTTP errors, malformed payloads and incomplete listings are not treated as successful empty feeds or definitive closures.
3. Use **Direct Apply** to open the employer's listing in a new tab; Ghostless does not submit an application. **Review link** marks saved or earlier observations that may have moved. If the original link fails, shows a different job or lands on a directory, search the employer’s careers site by title and location and check the job ID. A Workday posting reference is part of the URL and may differ from the employer’s search ID. Pay labels use only job-level ATS disclosures, not company-wide estimates. Optional résumé comparisons describe keyword similarity, not personal eligibility.
4. Select **Save this search** to reopen the same criteria after a reload and fetch current matches. If there are no matches in an available index, shorten the query, keep the query and clear filters, or clear the query and retain filters. If the live index itself is empty, the UI instead shows **Indexing company listings** or **Live listings unavailable**, with **Check again** to refetch without losing your criteria or saved data. No examples substitute for unavailable listings. Empty index results do not mean there are no jobs in that city.

Regional **Search & filter** links show all eligible roles, not one per company.
**Save this search** stores the criteria in this browser, not a role or an
email subscription. You can save while results load. Choose **Reopen** to
fetch current matches; from Tracker, use **View saved searches in Openings**.
Use **Tracker** in the public header to return to your saved roles on this browser,
including from Internships. Select **Saved** again to remove a role from Saved.
Sign-in links appear only when accounts are configured. Without a public snapshot,
regional and Ghost Index links open the corresponding filtered Openings instead.
When Openings returns a newer observation of the same tracked listing, Tracker
refreshes that browser’s saved copy without sending a list of saved roles or
changing notes, status or order. It does not poll employers for link availability.
Refreshing a live Openings page restores its last applied filters from that browser
history entry when the query uses recognized keywords or words from the public
result. It fetches current results from page one. This does not change the link
or create a saved search. Editing the query or company closes an open search
alert; reopen **Alerts** to review the new criteria. Explicit skill alerts remain
scoped to the selected skills.

Openings load independently of index counts and company-filter options, so slow auxiliary
requests do not delay the first results. At 1024px and wider, select a role or use
`J` / `K` or the arrow keys to move the Ghost X-Ray inspector through visible openings.
On smaller screens, tap a role to open its drawer. `/` focuses search and Escape
closes the drawer and restores focus. Listing history separates the employer’s
posting and update dates from when Ghostless first observed this listing ID and
last verified it in the feed. A later board attempt is not a verification. The
timeline only plots distinct ATS dates against a confirmed observation. Expand
the history for same-ID returns and possible matches to earlier listings.
For a saved role, Openings compares the saved observation with a later one on
this browser. Both must come from complete checks of the same listing. When
wording differs, it keeps at most one prior pay disclosure or explicitly labelled
requirements sentence (from short Ashby or Lever text) per field. Missing or
clipped text, other description edits and company estimates do not qualify.
Company pages distinguish recent employer dates from IDs first seen or missing
in a seven-day sample. Neither measures hires or replies.
Fuller meters indicate fresher date signals; flagged listings show a short bar.
Paste an HTTPS listing into search for a direct age check, or use **Check URL**.
**Save / Track** saves locally for guests or to
Workspace when signed in. Company alerts require separate email confirmation.
The theme button remembers dark or light mode. Animations respect reduced motion.

The UI needs no frontend build. `jobos/ui/static/css/` contains shared tokens
and layout styles, and `jobos/ui/static/js/bootstrap.js` loads native ES modules.
The wheel includes both directories. Restart the server after asset changes to
refresh the content version. A nonce-bound import map gives relative and dynamic
module imports the same versioned URL. Unversioned requests revalidate with ETags.

## 1-Command Quickstarts

### Run Locally (Python)

Use Python 3.11 or newer in a virtual environment. Install the latest published
version with `python -m pip install --upgrade ghostless`, or install this checkout
from the repository root with `python -m pip install -e ".[dev]"`. Then choose a mode:

```bash
# Try the offline demo with illustrative listings
ghostless demo

# Or start a live index using the 314-board catalog
ghostless live

# Or run full personal local radar + safe Playwright autofill
ghostless init
ghostless doctor
ghostless scan
ghostless serve --host 127.0.0.1 --port 8765
```

### Run with Docker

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

# Or personal local stack via Docker Compose
docker compose up --build
```

### Claude Desktop / Cursor MCP Setup (1-Line Config)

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

---

## Observation history and private reports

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

These commands read the configured, migrated storage. To enable the corresponding
private HTTP reports, set `GHOSTLESS_ADMIN_TOKEN` to a random secret of at least
32 characters and send it only as an `Authorization: Bearer` header over HTTPS.
`GET /api/admin/metrics?days=14` (1–90 days) and `GET /api/admin/company-requests`
return 404 if the token is missing or shorter than 32 characters. Both endpoints
share a limit of 10 requests per minute per IP per process, including authorized
requests. Never put a token in a URL. Restrict access to operators.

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

For HTTP failures, search the application logs for `http_errors`. Each process
emits one warning per nonempty status (404, 405 or any 5xx) every 20 seconds
and on graceful shutdown, even without a history database. Sum **count**, not
log lines, across replicas. For example, `http_errors status=404 count=3 families={"company_detail":1,"unmatched":2}`
separates a matched company route from requests without a route. Other fixed
families include `static`, `unmatched_api`, `receipt`, `auth_disabled`,
`admin_disabled` and `feature_disabled`. These counters contain no request
values or visitor classifications. They cannot explain past traffic, responses
served upstream, or visits to external job sites. An abrupt stop loses the pending batch.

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

## Chrome and Edge extension

Open `chrome://extensions` or `edge://extensions`, enable Developer mode and choose
**Load unpacked** → the repository's `extension` folder. The popup can disable
badges or switch between the two hosted Ghostless origins. The extension needs
a live index running this API. It does not sign in or submit applications.
See [extension privacy](https://getghostless.vercel.app/privacy#chrome-extension).

On direct HTTPS listings from Greenhouse, Lever, Ashby and SmartRecruiters,
review and save up to 100 jobs locally. **Mark applied** is a manual reminder
in this extension, not proof of submission. **Export for Tracker** downloads
`ghostless-saved-jobs.json` (UTF-8, format `ghostless-saved-jobs`, version `1`).
In live **Tracker → Import Chrome saves**, review the jobs before importing.
The file contains only title, company, canonical URL and optional location.
Imports do not fetch links, duplicate existing postings or overwrite private notes.
When Discover finds the same ATS, board and posting ID, its stage opens the
original Tracker entry. Local hiding follows that entry, even if the feed uses
a different link format. The imported copy stays unverified and keeps its notes.

For supported Greenhouse and Lever forms only, **Review contact fill** lets you
enter contact details for this review and approve individual empty fields.
The employer page can read filled values immediately. Check and submit the
application yourself. See [supported forms and export format](https://github.com/hkedia08/ghostless/blob/main/extension/README.md).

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

## Key API Endpoints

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
| `GET /api/feed.xml` | RSS 2.0 with query, location, company, freshness and [public discovery filters](https://github.com/hkedia08/ghostless/blob/main/README.md#discovery-filters). |
| `GET /api/scout/snapshot` | One consistent snapshot of up to 1,000 recently indexed listings with source health for browser Scout |
| `GET /api/scout/feed.xml` | Stateless Scout RSS 2.0 feed (`required`, `preferred`, `excluded`, `freshness`, `limit`) |
| `GET /api/scout/plan/status` & `POST /api/scout/plan` | Optional server AI criteria proposal; disabled unless `GHOSTLESS_AI_*` env vars are set |
| `GET /api/stats/live` & `GET /healthz` | Indexed companies, live/fresh/ghost counts, crawl status & cookieless counters |
| `GET /api/export/csv` | Export filtered roles to CSV. Up to 1,000 rows in live mode and 10 requests per minute per client IP per process. |
| `GET /companies/{slug}`, `GET /jobs/{region}` | Public employer and regional pages. Regions: `india`, `us`, `europe`, `remote`. |
| `GET /api/companies/{slug}`, `GET /api/jobs/hubs/{region}` | Read-only JSON from the same crawl snapshot. |
| `GET /sitemap.xml` | Canonical public pages, healthy active employers and hubs with at least five eligible roles. |
| `GET /livez`, `GET /readyz` | Process liveness (startup/restart) and serving readiness (traffic), respectively. |
| `GET /og-image.png`, `GET /og-image.svg` | 1200×630 raster preview and legacy vector image |
| `GET /robots.txt` | Crawler rules and canonical sitemap location |

### Health and rollout checks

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
the server or included as export criteria. API callers can set `limit` up to 5,000;
`X-Export-Total`, `X-Export-Limit` and `X-Export-Truncated` disclose truncation.
Existing `status` and `min_score` parameters remain supported.

Set `GHOSTLESS_WEBHOOK_URL` (HTTPS Slack, Discord, Telegram, or JSON webhook) for real-time alerts whenever fresh `HOT` roles drop.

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

Public ATS refreshes make up to three attempts for timeouts, rate limits and
server errors. Backoff includes jitter and respects `Retry-After` up to five seconds.
Three consecutively exhausted boards pause that provider for 60 seconds in the scan.
`/healthz` exposes per-provider counters under `indexing.by_ats`. Subtract `skipped`
from `boards_err` for failed attempts at distinct boards; retries are separate.
Failed and skipped boards retain prior openings; only a complete successful feed can close them.
SmartRecruiters is read in pages of 100 up to 1,000 postings per board.
The 35 Workday boards use up to 120 global postings plus 40 from exact India
facets per board, deduplicated by requisition. Each Workday cluster runs one
request at a time. The container installs `curl-cffi` via `requirements-saas.txt`;
guest installs use HTTPX when it is absent. Both transports pin vetted public
addresses and reject redirects. A challenge pauses that cluster for 15 minutes
within the scan, not the others. The next scheduled scan tries the oldest
attempts first within each cluster, with never-attempted boards first.
Within one scan, a Workday retry resumes at the interrupted page, not page one.
The budget remains at most three 20-second attempts per board, not per page.
Only fully validated pages contribute observations; a resumed window never closes
unseen jobs. In operator logs, `Workday board=` records the catalog tenant,
`outcome=retry` or `outcome=terminal`, attempt number, global/India window,
offset, stage, reason and distinct validated count, not response text or URLs.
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
browser-local TXT/Markdown/PDF resume upload/reload/clear. Compressed PDF streams
are bounded by their byte length or checked without delimiter newlines; unreadable
or scanned PDFs offer paste instead. Complex PDF encodings remain best-effort.
Vercel rewrite deployment and real employer application availability require
post-deployment checks; the suite never submits applications.

<!-- mcp-name: io.github.hkedia08/ghostless -->
