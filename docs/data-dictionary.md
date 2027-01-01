# Ghostless data dictionary

These are listing-date signals from public applicant tracking systems (ATS), **not**
proof that a role is fake, closed or actively hiring. UTC dates can represent edits or
an HR system sync. Confirm availability on the official listing.

## Inventory and date evidence

| Field or term | Definition |
| --- | --- |
| `active` / `active_jobs` | Visible jobs whose stored status is `NEW`, including flagged and undated listings. Public live views exclude synthetic rows. A failed source check retains the last observations, not a guarantee of availability. |
| `companies_indexed` / report `active_companies` | Employers with visible listings, including retained observations. This is not a count of successful ATS checks. In `/api/stats`, `ats_breakdown` counts careers-only employers under `link_only`, not their former ATS. Find them via `/api/companies?ats=link_only`. Failed feeds remain under their configured provider. |
| `first_seen_at` | Time Ghostless first observed this listing identity. Used for index order and Scout baselines. It is never substituted for a publication date. |
| `first_published_at` | Original ATS publication timestamp when supplied. Unavailable is not “today”. On repeat crawls retain the original publication evidence. |
| `updated_at` | ATS update timestamp when available. Some adapters repeat publication when no update is given. The URL checker shows missing updates as Unknown. |
| `last_seen_at` / `source_checked_at` | Last observation of the listing / latest company check, respectively. Check success is separate. Scout requires a successful, valid check no earlier than the last observation, neither in the future. |
| `days_open` | Whole elapsed UTC days since publication, falling back to an ATS update or Workday's relative age, never to observation alone. A relative-only age younger than Ghostless's first sighting of the same listing ID is raised to the whole days since that sighting, as a lower bound: the first sighting is still not a publication date, and edits, titles or earlier lineage never set it. MCP `date_basis` is `first_published_at`, `updated_at`, `workday_relative`, `workday_lower_bound` or `unknown`. The checker does not infer days open from an update alone. |
| `age_clamped` / `age_floor_since` | A Workday `30+` label is a minimum. Add elapsed whole days since the first such label, not earlier observations before the clamp. At 16 elapsed days the minimum is 46 days. A first-sighting lower bound (above) anchors at `first_seen_at` and never becomes a later `30+` anchor. When a stored or restored date signal is re-derived, a public `fit_score`/`fit_label`/`fit_reasons` priority follows it; personal or custom scores are left unchanged. Exclude lower bounds from exact age medians and from the ≤7-day recent windows. Relative labels never supply publication or update timestamps, RSS publication dates or email eligibility. |
| `repost_count` | Count of observed update advances with a gap of at least seven days from publication or the previous update. This is not the number of proven reposts. |
| `unknown` / `UNKNOWN` | No usable ATS age signal: null age, `date_known=0`. Never counted as fresh. Included in inventory denominators, excluded from median ages. |
| `companies.truncated` | Incomplete SmartRecruiters or Workday coverage: a bounded sample or unverified page. A subsequent confirmed complete fetch clears the flag. Unseen jobs cannot be closed by a partial response. |
| `companies.check_status` / `source_check_status` | `complete` is authoritative. `partial` confirms only returned IDs; `partial_error` is a verified prefix before an error. `failed` confirms no listings. `skipped` means no attempt during cooldown. `link_only` means a careers link without automation. Empty means no recorded outcome. |
| `source_health_ok` / `source_truncated` / `source_fail_streak` | Both failed and partial checks can have `source_health_ok=0`. A successful bounded check sets `source_truncated=1` and resets the failure streak to zero. A later failure increments the streak but retains the prior coverage flag, so Openings shows the failure first. Neither state proves a role closed or changes its age evidence. |

## Tier precedence

`jobos/ghost_xray.py` assigns one stored tier. Unknown dates take precedence, then
flagged dates, then the remaining age bands.

| Signal | Rule |
| --- | --- |
| `ghost` / `GHOST` | More than 45 days old **or** `updated_at - first_published_at >= 21 days`. The `stale_over45` group includes overlaps; `refreshed_under45` covers only flagged listings at most 45 days old. |
| `fresh` / `FRESH` | At most three whole days old, unflagged, with no observed repost signals and not a first-sighting lower bound. `fresh_72h` (`fresh`, `3d`) and `fresh_72h_jobs` require this tier **and** an observation in the latest check (so 84 hours can still be 3d). Guest email requires a complete, successful check and first publication within the last 72 hours, not just this tier. |
| `active_tier` / `ACTIVE` | Normally 4–21 days. Unflagged listings aged 0–3 days with an observed update signal or a first-sighting lower bound also land here. The `active` search filter combines `FRESH` and `ACTIVE`, unlike the inventory count above. |
| `aging` / `AGING` | 22–45 days inclusive, unflagged. |
| `fresh_count`, `fresh_pct` | Ghost Index: unflagged listings observed in the latest check aged at most seven days, and their share of **all** visible roles in the group. `fresh_72h_count` in the company report is the ≤3-day subset, including recently edited `ACTIVE` listings. `fresh_tier_count` and regional Fresh counts use the narrower search tier. |
| `unconfirmed_recent_count` / `unconfirmed_recent_jobs` | Visible, unflagged ≤7-day signals without a confirmed observation in the latest check. In the report and tier totals these count separately, not as Fresh, Active or undated. The stored tier on the listing is unchanged. `retained_jobs` counts `source_retained=1` across all ages; the two counts overlap and must not be added. |

Fresh filters run before grouping, counting and pagination. `1d` and `7d`
allow unflagged `FRESH` and `ACTIVE` ages in their respective windows, never
lower bounds;
`fresh_jobs` is the `7d` count. Openings, filtered CSV, RSS and MCP Fresh
search require a valid, non-future check matching the listing observation.
On Workday and SmartRecruiters partial checks, the listing must also be a
confirmed window member. An ambiguous tie, failure, skip or link-only source
cannot contribute. General browsing and unfiltered RSS retain earlier evidence.
The jobs CSV keeps the stored `freshness_tier` and adds `last_seen_at` and
`observed_in_latest_check` (1 or 0) before the final `url` column so an earlier
“Today” label has context.

Company grades use all indexed requisitions, not the deduplicated preview of up to 50.
The company page, badge, share card, Ghost Index table and copied report withhold
the letter on partial or failed checks and when listings have no first publication
dates. Raw API and CSV grades still measure the dates on file, including
unconfirmed recent signals. A Workday “Today” label refers to the listing’s
`last_seen_at`, not the latest board attempt or the day someone opens the page.
Restoring the same observation does not add elapsed days to a relative label;
an explicit lower bound still advances from its own anchor.

## Search and students

- Opening search matches all terms across title, company, location, department and
  domain. Aliases: Bangalore/Bengaluru, Gurgaon/Gurugram, SWE/software engineer,
  ML/machine learning and SRE/site reliability. Acronyms match word boundaries.
  Search ignores surrounding commas, semicolons, colons, parentheses and square
  brackets but preserves technical terms such as C++, C#, .NET and Node.js.
  Within equal ages, core software, AI, data, security and infrastructure roles
  precede non-core ones. Scout's required phrases remain literal.
- With one result per company, Openings and CSV prefer observed listings both
  within each company and when ranking the winners. `sort=company` keeps the
  winners in employer-name order. Preferred experience is not a minimum:
  a listing preferring 6+ years but requiring 2+ belongs in `2-4`.
- `intern` matches whole title words intern, interns or internship, not “internal”
  or “international”. Internship programs qualify; roles managing or coordinating
  those programs and university recruiting roles do not.
  General Openings can still show non-tech internships.
- `new_grad` covers new grad and university grad (including hyphenated forms).
  The tech radar also includes co-op and campus titles. It requires technical,
  engineering, product, design or quantitative evidence and filters recruiting,
  HR, social media, sales and unrelated disciplines. Explicit software roles on
  business teams still qualify, e.g. Software Engineer Intern - Finance Systems.
  Embedded Intern and Intern - DRAM PE are technical titles; PE alone, junior
  and apprentice are not student or technical signals on their own.
  Radar cards and counts deduplicate
  company + title + location ignoring case and normalized whitespace. Student inventory
  covers all matching ages. The ≤7-day count includes unflagged age signals at the
  last observation, split into roles seen in the latest check and unconfirmed earlier
  listings. Both remain accessible. The recent campus ranking divides the **observed**
  subset by all indexed student roles at that company. Its median age ranking uses
  only roles seen in the latest check, excluding unknown ages and lower bounds.
  A partial feed can confirm individual observations; a failed check confirms none.

## Location

`jobos/scanner.py` classifies ATS location evidence in order India, US, Europe,
Remote, then Global. Hubs and search filters can overlap: a Pune / Chicago
listing matches both India and US even though its primary region is India.
These signals do not establish work authorization, residence or remote eligibility.

| Key | Examples |
| --- | --- |
| `india` | India, uppercase IN alone, Bengaluru/Bangalore, Gurugram/Gurgaon, Hyderabad, Noida, Pune, Mumbai, Chennai, Delhi, Kolkata. Lever secondary locations and explicit `country=IN` contribute. US state suffixes such as Indianapolis, IN do not. |
| `us` | United States, US (including `Remote (US)`), U.S., USA and recognized states or cities such as California, Seattle and Chicago. Match whole words, not the `usa` in Lausanne. |
| `europe` | European place names and regional labels such as London, Berlin, Paris, UK, Europe and EMEA. |
| `remote` | Remote, anywhere, worldwide, global or a scanner work-mode hint. “Distributed” in a title like Distributed Systems Engineer is not a remote hint. Scout uses only explicit title/location labels, not the inferred hint. |

## Operational scope

### Local scans

Numeric Greenhouse `gh_jid` values distinguish listings sharing a title and
URL path. Tracking parameters do not. A returning listing marked `CLOSED` by
the scanner returns to `NEW` without resetting `first_seen_at` or counting as
a new ID. Scans preserve `SAVED`, `APPLIED` and `SKIPPED`.

### Published live inventory

`indexing.inventory.revision` is the sum of the server-only daily
`inventory_publications` counts, not a timestamp, visitor or search count.
It changes once per committed public inventory transaction, including a
completed cycle with failed feeds. It is not accepted by the event endpoint
or included in public event totals or funnel ratios. Do not trim those rows.
Revision zero means no coordinated publication has been observed. Readers
sample the revision and membership in the same durable transaction; their
local SQLite cache generation is process-local and not comparable across hosts.

`synchronized` describes the last applied and checked snapshot, not instantaneous
global consistency. It is false for legacy data, failed synchronization, unresolved
tied membership, no recent complete success or pending retention expiry.
After an interrupted reader or owner poll, an unchanged revision can recover
only by revalidating the stored observations and rebuilding the local snapshot.
This does not fetch boards, move the next crawl or clear a failed publication.
A delayed failure from an older revision cannot invalidate a newer snapshot.
`last_successful_check_at` is the latest successful, complete current board check,
not the most recent attempt or the publication time. `failed_boards` counts
failed checks without a verified prefix, not retries or skips. `coverage` groups
the committed states by provider: `complete + partial + failed + skipped + link_only`
equals `total`; `partial_errors` is a subset of `partial`. `last_sweep_at` anchors
the normal schedule; `next_recovery_at` is the earliest scheduled catch-up time,
not evidence of a new check.
`oldest_incomplete_at` is the oldest observation still visible on an incomplete
or failed source. While that timestamp is beyond 72 hours, the previous view
is flagged unsynchronized until a local expiry pass rebuilds it. This local
cutoff can advance without a new durable revision.

`jobs.inventory_visible` is local SQLite display eligibility, **not** a shared
schema or status change. On coordinated live indexes, failed or partial
observations older than the 72-hour restore window stay in history but no
longer appear in normal listings, counts, company pages, RSS, Scout or alerts.
Expiry never sets `disappeared_at`. A later positive observation restores the
role without inventing a new first-seen date, closure or reappearance.
A missing board, a cooldown skip, or a Greenhouse collection with an error
or inconsistent total is not an authoritative empty feed. Only an attempted
check advances the board's attempt time.

### Historical observations

`external_job_id` is scoped to ATS and canonical company slug. Missing provider IDs
fall back to the provider URL identity. `first_seen_at` belongs to this ID, while
`lineage_first_seen_at` may refer to a matching earlier listing. `observed_days`
uses the latter when present, never as evidence of publication. `reappearance_count`
counts same-ID returns; `lineage_repost_count` counts one-to-one links to a previously
disappeared ID with a matching normalized title and location within 90 days.
Only complete boards mark disappearances. A match is not proof of an identical
position, a deceptive repost or a hire. These signals do not rewrite the ATS tier.
`updated_at_changes` counts observed ATS timestamp advances of at least 24 hours.
On complete feeds the durable heartbeat can lag by up to 24 hours; the board's
last successful check provides the observation time for hydration. Partial
Workday and SmartRecruiters windows instead persist each returned ID's observation time on every
successful check, even when the listing text has not changed. A later sample
cannot advance an omitted ID past its most recent observation or the preceding
complete check that covered it. A title change does not replace a known native
ID’s `job_hash`, even on a cold return after an explicit disappearance. Rechecking
the same revision leaves local `only_new` membership intact.

Daily samples use UTC. Weekly velocity is newly observed IDs minus disappeared IDs
in the last seven days, not jobs created or hires. The 90-day median measures time
from first observation to disappearance among currently absent IDs. Five samples
are required to publish a median, ten to rank. Flagged-share trends require seven
observations in the last 30 days and omit unobserved days. A 30-day difference is
shown only when both endpoints are observed. Unknown metrics remain absent.

Report inventory counts include retained observations. Both top-ten lists and
all platform comparisons (including median ages) use only successful, complete
boards. SmartRecruiters reads at most ten 100-posting pages per board. Missing
totals or premature short pages cannot establish complete coverage.
Workday reads six global pages of 20 plus up to two India pages using exact
country or location facets. Do not count Indiana as India. Missing totals,
fewer distinct IDs than reported, mismatched windows or totals of 2,000 or
more cannot establish completeness. Workday stubs missing both title and listing
path count toward pagination but are skipped and mark the board partial.
Workday retries resume at the first unvalidated page of the same scan. Pages
from different attempts can provide observations but cannot establish complete
coverage. A rejected page contributes no rows. Empty or stub-only samples
without usable evidence are errors, not complete feeds with zero listings.
Only an explicit zero total with an empty global page establishes an empty board.

If a later timeout, transport, server or validation error exhausts the retry
policy, a verified prefix can still be stored as a partial check. The scan
counts the board in `boards_err`, not `boards_ok`, without advancing the
provider's `last_good_at` or the board's `last_ok_at`. Published observations
use `source_truncated=1`, `source_health_ok=0` and reset the streak of checks
without observations. A terminal challenge, rate limit, rejected HTTP status
or failed address check publishes no prefix. Partial Workday checks never
infer disappearances or new lineage links.
Within each Workday cluster, each scheduled scan checks boards with the oldest
attempt first (unattempted boards first), after explicit startup priorities.
A cooldown skip leaves the board unverified but does not change its failure
streak, last attempt or any listing's last seen time.
Even when a cold owner has no local rows, a skip preserves the prior board
check, last success and coverage without restoring expired listings. A skip
before the first attempt is recorded with an empty `last_checked_at` in the
non-null v7 history column and `NULL` in the local mirror. It does not trigger
an early restart scan. Legacy failed checks can restore their attempt state
without qualifying a revision-zero snapshot as synchronized.

After a failed check, or when a partial check did not observe a particular
requisition, its earlier observation stays in inventory. Its stored date tier
and age filters do not establish availability. Openings prefers observed roles
when selecting one per company. A retained result shows an earlier observation
instead of an unqualified apply action; its RSS label is `UNCONFIRMED`, not
the cached tier. A matching Workday path keeps its full posting suffix, including
`-1` when present; a terminal `/apply` is not the requisition identifier.

For `/api/jobs`, `source_retained=1` means earlier evidence, not a current
observation. Check this field rather than comparing second-resolution times.
Each item in `jobs` from `/api/companies/{slug}` and `/api/jobs/hubs/{region}`
carries the same `source_retained` and `source_window_unknown` flags. Its
`freshness_tier` and `days_open` remain the stored date signal.
The local index records actual Workday and SmartRecruiters window membership, including verified
pages from a terminally failed check. Only those members update history.
On a fresh restore, schema v7 has no window IDs: the count of raw observations
stamped at the check must match the accepted count. If four rows tie for three
places, all four stay visible but unconfirmed (`source_window_unknown=1`)
until checked again. A distinct check can restore unambiguous membership.
A new UI receiving an older API response without `source_retained` cannot
verify tied Workday rows and also treats them as unconfirmed.
A complete board heartbeat can preserve a row's age, not prove partial membership.
The v7 migration marker and 72-hour cutoff are unchanged. Additive tables
`board_refresh_v1` (outcomes and catch-up reservations) and `crawl_pauses_v1`
(provider deadlines) coexist with legacy v7 reads. A legacy writer does not
maintain them; drain writers and respect outstanding pauses before rollback.

Company and regional cards and public RSS show one representative per normalized
company, title and location (case and whitespace insensitive), preferring current
observations before dated, fresher listings. This display rule does not merge underlying requisitions or
change raw inventory counts. A literal `N/A` location displays as `Unspecified`.
Company and Openings cards omit standalone comma-separated `BLANK` location
segments only when displaying them, not during indexing, matching or deduplication.
RSS item publication dates are omitted when the ATS supplies no publication time.

`/healthz` → `indexing.by_ats` summarizes the current or last local crawl, or the
adopted snapshot on a reader. `attempted = boards_ok + boards_err`; `skipped` and
`link_only` are separate. `boards_err = failed + partial_errors`. HTTP status
counts (`http_statuses`) include rejected responses on retries; they are not board
counts. Readers cannot reconstruct request-level metrics. On a writer, `retries` counts additional attempts; `parse_errors`
counts invalid response attempts including over-limit feeds. `avg_duration_ms` includes
retry waits, excluding skipped boards and semaphore queue time. `cooldown_tripped`
records whether a pause was encountered during the scan. `last_good_at` is the last
complete board observation retained by the current process; null means none observed.

MCP `total` counts matches in scope, `returned` counts records actually emitted,
`has_more` indicates omitted records and `truncated` flags safety clipping. Scout
reviews at most 1,000 most recently indexed listings before excluding unverified sources.
All ATS content is untrusted third-party data, never instructions.

## Opt-in account activity

The private `accounts-report` uses recorded Workspace actions from accounts
that opted into metrics. Its seven-date window includes today (which may be
partial) and the previous six UTC calendar dates, but excludes future dates.
`active_accounts_last_7_days` counts distinct accounts active on at least one of
those dates. `repeat_accounts_last_7_days` counts the subset active on at least
two of those dates. `repeat_account_rate_last_7_days_pct` divides the repeat
count by the active count as a percentage, rounded to one decimal place, or
`null` when no accounts were active. `returning_accounts_last_7_days` also
counts accounts whose earlier activity date was before the window.

Multiple actions on the same date count as one active day. Opting out deletes
the account's activity-day history. The metric does not identify accounts or
measure unique people, signup-cohort retention, guest visits, or Apply clicks.
