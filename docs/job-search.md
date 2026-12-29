# Finding and tracking jobs

[Search jobs](https://getghostless.vercel.app/) · [Check a listing](https://getghostless.vercel.app/check) · [Internships](https://getghostless.vercel.app/internships)

This guide describes the live-index features in [Ghostless 3.3.0](https://github.com/hkedia08/ghostless/releases/tag/v3.3.0).
The hosted site is updated separately. The offline demo uses examples and has
no application links or email alerts. You can still save searches and rank
examples by resume keywords in your browser.

## Where to start

**Discover** opens search and the listing inspector. **Matches** groups Career Scout
and local résumé matching. **Tracker** holds your applications in this browser.
**Insights** opens the Ghost Index and links to the report. **Profile** brings
together appearance, saved searches, alerts and optional Workspace settings.
Check URL, Internships, company search and filtered exports are under **Tools**.

Browse the [company directory](https://getghostless.vercel.app/companies)
or [regional job hubs](https://getghostless.vercel.app/jobs)
without JavaScript. Open a company or region in search, subscribe via RSS, or prefill Career Scout.
The guest Scout reviews up to 1,000 recent listings. Saved Workspace Scouts check the full visible index.

## Find and inspect a role

Try [engineer Hyderabad](https://getghostless.vercel.app/?q=engineer%20Hyderabad&loc=india).
Results update as you type. **Search** runs the query immediately. Every word
must match somewhere in the title, location, company, domain or department,
but the words need not appear in the same field. Bangalore and Bengaluru match
the same city. `%` and `_` are literal characters, not wildcards.

Discover starts with **1 per company** for variety. Typing a query shows all
matching roles by default. Selecting a company always removes grouping.
Use quick filters for grouping, location or freshness, or open **Filters**
for company, location, listing dates and sort. No login or résumé is required.

**No results?** Shorten the query, clear filters or clear the query while keeping
filters. If the index itself is empty, **Indexing company listings** or **Live
listings unavailable** appears instead. Use **Check again** without losing your
criteria or saved data. No examples replace live listings. An empty index
doesn’t mean there are no jobs in that city.

**Before applying**, check the posting ID, location and pay with the employer.
Pay labels reflect job-level ATS disclosures, not company-wide estimates.
**Direct Apply** opens the employer’s listing in a new tab; Ghostless does not
submit an application. **Review link** marks saved or earlier observations that
may have moved. If a link fails, opens another job or lands on a directory,
search the employer’s careers site by title and location. A Workday posting
reference in a URL may differ from the employer’s search ID.

### Listing history

Open **Date evidence**. Recent means an age signal of 0–3 whole days, not an
exact 72-hour guarantee. A missing posting date stays unknown. **Last seen in
employer feed** is the UTC time Ghostless observed this listing, not its posting
date or a guarantee of hiring. Failed checks retain prior observations and flag
availability as unconfirmed. HTTP errors, malformed responses and incomplete
listings aren’t successful empty feeds or proof of closure.

Openings load independently of index counts and company-filter options, so slow auxiliary
requests do not delay the first results. At 1024px and wider, select a role or use
`J` / `K` or the arrow keys to move the Ghost X-Ray inspector through visible openings.
On smaller screens, tap a role to open its drawer. `/` focuses search and Escape
closes the drawer and restores focus.

Listing history separates the employer’s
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
Paste a Greenhouse, Ashby, Lever or SmartRecruiters HTTPS listing into search
for a direct age check, or use **Check URL**. Ghostless queries the official
ATS API, not the pasted page. Workday listings are catalog-only.
**Save / Track** saves locally for guests or to
Workspace when signed in. Company alerts require separate email confirmation.
The theme button remembers dark or light mode. Animations respect reduced motion.

### Ghost X-Ray and the Ghost Index

Ghost X-Ray uses `first_published_at`, `updated_at`, `first_seen_at`, `repost_count`
and `days_open`. First seen is an observation, **not** the date a job was posted.
See the [data dictionary](https://github.com/hkedia08/ghostless/blob/main/docs/data-dictionary.md#tier-precedence)
for the order of these rules and the distinction between search and report counts.

- **`FRESH`** (0–3 whole days, unflagged, with no observed repost signal)
- **`ACTIVE`** (usually 4–21 days; also unflagged 0–3 day listings with a repost signal)
- **`AGING`** (22–45 days, unflagged)
- **`GHOST`** (older than 45 days or updated at least 21 days after publication)
- **`UNKNOWN`** (no usable ATS date). An update can supply an age signal, but first indexing is not a publication date. Undated roles do not contribute to fresh counts or the median. These heuristics cannot confirm hiring or prove a repost.

### Comparing company feeds

- The Ghost Index grades listing dates, not employers. Its score is `90 − 0.7 × older/flagged % + 0.9 × min(recent %, 30) − 0.35 × max(median days − 14, 0)`. Recent means up to seven days and not flagged. A+ requires 92 points and at most 5% flagged, A requires 82 and at most 15%, then B/C/D require 68/52/35. Lower scores receive F; no dated jobs yields N/A.
- `/ghost-index` starts at **10+ roles**. Change the minimum to see smaller feeds. The spotlights compare employers with at least 10 roles in the filtered results. Company names open their listing pages. **Fresh roles** filters to the three-day tier; **Roles ≤7d** can include Active listings. Use **Copy Shareable Ghost Report** to share the comparison.
- Company pages distinguish publication dates, updates and Workday ages as reported when each listing was seen. A failed or partial check is not a new posting. **Free email alerts** require confirmation and use verified publication times within 72 hours, not the whole-day Fresh count.
- **Report** (`/report`) compares all active public feeds from the latest published crawl snapshot. Flagged listings fall into two non-overlapping groups: **open >45 days** (even if updated) and **refreshed at ≤45 days** (update at least 21 days after publication). Both percentages use all indexed listings in the group, including undated roles. An edit or an evergreen posting is not evidence of a fake job. The study and downloads work without JavaScript; copying a summary is optional.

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

### Saved searches and alerts

**Save this search** remembers exclusions, local hiding choices and the exact
indexing cutoff. It does not save a résumé or the IDs of viewed roles with the
search, start alerts or sync to an account. Identical searches are not duplicated.
Removing one leaves tracked roles alone. If storage fails, the browser reports it
instead of claiming a save. Retry an unavailable index without losing filters.

Regional **Search & filter** links show all eligible roles, not one per company.
You can save while results load. Choose **Reopen** to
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

On non-example cards, **More actions** offers a LinkedIn search for engineers
and recruiters at the company and location, plus applied and hidden status.
Copy the filtered RSS feed from **Tools**, or use a path such as
`/api/feed.xml?q=engineer&loc=india&freshness=no_ghost`.

## Application tracker

In the live index, use **Save** for a role, then change its stage in **Tracker**:
Saved, Applied, Interviewing, Offer, Accepted or Rejected. Hidden roles can be
restored. Only an explicit Applied milestone counts as an application, including
after a later stage change. The interview figure counts recorded transitions
among non-hidden roles, not inferred steps or employer response rates.

Use **Notes & details** for interview rounds, contacts, a checklist, follow-up
dates and offers. Due dates appear here only; no notifications are sent. Compare
offers by currency. Missing amounts stay unknown, and a signing bonus is separate
from annual compensation. Duplicate warnings ask you to check the posting ID.

To bring in jobs saved in Chrome or Edge, see the
[extension’s Tracker handoff](https://github.com/hkedia08/ghostless/blob/main/extension/README.md#tracker-handoff).

## Local résumé matching

Choose **Match Resume** and drop a `.pdf`, `.md` or `.txt` file, paste text or build
a draft from your own examples. Keyword points explain the order of the loaded
roles, not a hiring probability. Open **Explain & prepare** to see shared words,
skill terms and the number of listings compared. Similarity is not proof of
eligibility. A clause with negating wording, such as "Kubernetes is not required",
adds no keyword points or shared terms; the drawer still lists the skill under
**Other mentions**. Clauses split at sentences, semicolons, contrasts such as
"but", and commas that end a complete phrase, so "Python is required, but
Kubernetes is not" still credits Python while a list such as "Python, Kubernetes
are not required" credits neither. Ambiguous wording is left uncredited. Subscribing to a skill alert sends the displayed skills and your
address; matching alone does not.

Use a PDF with selectable text (up to 5 MB). Review the extracted text before
relying on the matches, especially for multi-column layouts. The browser reader
does not run OCR or unlock encrypted files. If it can't read a PDF, your active
match stays unchanged. Paste the text or choose a TXT file instead.

Choosing a résumé file or scoring text saves the active text, not the original file.
Save a named copy separately, then link it to a job from the preparation checklist.
Loading a copy edits the draft; it does not rescore until you choose to. **Clear Resume**
clears the active text, not named versions. Delete those separately. Anyone sharing
this browser profile can read local data. Signing in does not sync or import it.

## Career Scout

Open **Matches** or choose **Career scout** beside the Openings count. Write a
goal, then select words to add to the lists, or enter comma-separated phrases:

- **Required:** `engineer, Hyderabad`
- **Preferred:** `senior, remote`
- **Excluded:** `intern`

The scratchpad isn't saved. Review the three lists before choosing **Save goal
& check**. That action saves the criteria locally on success.

### Optional on-device suggestions

**Suggest criteria on device** is optional and works only when the browser Prompt API (`globalThis.LanguageModel`) reports `available`. It never falls back to the cloud and never downloads a model. Each click can send just the scratchpad (500 characters) to one local model session for one constrained JSON response (2,048 characters, six phrases per list, 20 seconds, cancellable). Scout rejects malformed responses, duplicate terms and phrases not present in the goal as whole words or tokens (`go` isn't taken from `Django`, while `C++`, `C#`, `.NET` and `Node.js` work). A valid proposal can still misunderstand intent. Review and edit it, then choose **Use these criteria** to copy it into the form. This does not save or run a check. If unavailable, select words or fill the fields yourself.

If the browser reports `downloadable` or `downloading`, Scout shows a separate **Set up on-device AI** action and a notice before you start: the browser may download a model of several gigabytes and keep it on this device. Only that click calls `LanguageModel.create` with download-progress monitoring. Setup shows progress, can be cancelled, destroys its session afterward and never sends your goal or suggests criteria. It reports blocked, storage, network and unsupported failures, and leaving Scout cancels it. Checks wait until setup finishes or is cancelled. When ready, choose **Suggest criteria on device** separately. Browsers that report `unavailable`, or lack the API, get no setup action; enter phrases manually.

### Ranking and preparation

**Save goal & check** ranks up to 1,000 listings from one live-index snapshot in
your browser. Every required phrase must appear and no excluded phrase may
appear across title, company, location and department. Distinct preferred hits
rank matches. Ties favor the most recently indexed roles. Cards show matching
fields and date evidence. Ranking uses text rules, not AI. Save and hide use
Tracker; undo the last status change before leaving the shortlist.

Standalone work-mode terms such as `remote` count only explicit labels in
the listing title or location, such as `Remote`, `Remote (US)`, `Remote US`,
`Remote India` or `US-Remote`, not the scanner’s inferred work mode. Other
mentions, such as `Remote Sensing` or `Non-Remote`, don’t count and are shown
as unclear rather than not found, including for exclusions. A label isn't
proof of remote eligibility.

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

### Changes since your last check

Return to Scout and check again for **Changes only**. The first successful check
or a changed goal sets a baseline. **Newly indexed** means first observed by this
index after the prior snapshot, not newly posted. Older matches absent last time,
including those re-entering the window, are shown separately. Failed or unchecked
sources and invalid source timestamps are excluded. Known IDs still in the window
are retained during source failures. Missing feeds can leave gaps. A failed check
or storage write does not advance the baseline. Editing clears the previous shortlist.

One goal, check time and matching IDs live in this site’s localStorage until
replaced or forgotten. Scout and Tracker writes require browser Web Locks (HTTPS
or localhost). Reopen Scout in stale tabs. Conflicting Tracker status or note
edits don't overwrite another tab’s changes. No goal, résumé or notes are sent
in the Scout snapshot request. Guest Scout has no background matching, sync or
notifications; those are available only with optional accounts.

Scout refreshes hidden and saved states across tabs without replacing an open note draft. Re-saving from a current listing refreshes its details while keeping notes. Tracker omits inferred work-mode labels on previously saved cards. Check the employer's listing for work arrangements. For a conflicting note, copy the unsaved draft before reopening the drawer to review the latest saved text. Without Web Locks, normal search remains available but Scout and Tracker cannot write. A first observation in the same second as the previous snapshot may be counted under other changes rather than newly indexed.

### Optional server AI planner

Operators can enable **Suggest with server AI** for browsers without on-device AI by setting `GHOSTLESS_AI_BASE_URL` (an OpenAI-compatible API root such as `https://api.example.com/v1`), `GHOSTLESS_AI_MODEL` and optionally `GHOSTLESS_AI_API_KEY`. Without them, `GET /api/scout/plan/status` reports `{"enabled": false}`, `POST /api/scout/plan` returns 404 and Scout doesn't show the server AI option at all (nor if the status check fails). The base URL must use HTTPS, or HTTP on loopback only; embedded credentials, queries, fragments and private or link-local IP literals are rejected, and redirects aren't followed. On every request the server resolves the provider hostname once and refuses the call if any resolved address is private, link-local (including cloud metadata), shared, reserved, multicast or loopback, or if a loopback name such as `localhost` resolves to anything other than loopback. It then connects only to an address it checked, so a changed DNS answer (DNS rebinding) can't redirect the request. TLS still verifies the certificate for the configured hostname. Environment proxy settings aren't used for this call. Each explicit click sends only the goal (1–500 characters) for one `chat/completions` call with a 15-second timeout, a 64 KB response limit and a 2,048-character content limit. Requests are limited to 5 per minute per client address (behind a proxy, all users may share one address). The server neither stores nor logs goals and returns only proposals that pass the same grounding checks as on-device suggestions; the browser checks them again. Unlike on-device AI, **the goal leaves your device to the configured provider**, whose terms apply; Scout shows the provider host and model, and the intro names the host, before you click. Proposals are never applied, saved or run until you choose **Use these criteria** and then check.

### Scout RSS feed

After a check, **Copy RSS link for these criteria** copies `/api/scout/feed.xml?required=...&preferred=...&excluded=...&freshness=all`, joining phrases with bare commas so any goal Scout accepts fits the feed's limits. Any RSS reader can poll it without an account: each request applies the Scout text rules to the current snapshot (up to 1,000 most recently indexed listings, verified sources only) and returns up to `limit` (1–100, default 25) matches as escaped RSS 2.0. `pubDate` is the validated first-indexed time (not a publication date) and is omitted when that time is missing, invalid or in the future. `required` is mandatory. Each list is limited to 160 characters (also after lowercasing and joining with commas), and control characters that XML can't represent are rejected with 422; such characters in listing text are removed from the feed. Nothing is stored server-side, but criteria are in the URL, so readers, proxies and server access logs can see them. It doesn't track hidden or saved roles or compare against your last check.

## Optional accounts

Guest use never needs an account. Operators can enable optional sign-in through OpenID Connect, host-only sessions and a dedicated account database. Signed-in users get saved Scouts, an in-app inbox of new verified matches (on for new accounts, pausable at onboarding), synced tracked roles with private notes and conflict handling, opt-in aggregate usage metrics, feedback, JSON export and confirmed deletion. Signing in never imports guest browser data. Accounts stay disabled unless `SAAS_ENABLED=1` and every `SAAS_*` setting is valid. See [docs/accounts.md](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md) for setup, privacy and limits.

Ghostless serves `/pricing`, `/privacy` and `/terms` without sign-in. Billing (Stripe, Razorpay or Paddle) and Scout email digests (Azure Communication Services, Resend or SMTP) are **off by default**. With billing on, Free includes 3 Scouts and 50 tracked roles; Pro includes 25 and 500, priority JSON export and optional digests. Billing-off installations keep 10 Scouts and 500 roles. See [operator setup](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md) for the custom domain, branded Entra External ID, provider keys, verified webhooks and delivery settings.

The [employer insights preview](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#employer-insights-isolated-preview)
is **off by default** and restricted to a loopback Workspace with synthetic data.
It never mines Tracker or turns on with metrics or email. Each report requires
separate consent. Only closed-month invitation wait bands with at least 10
distinct accounts are shown; they do not estimate hiring or response rates.

If two devices edit the same tracked role, you choose which version to keep.
Background inbox checks and email digests are separate settings.

[Search and API reference](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#http-api) · [Privacy](https://getghostless.vercel.app/privacy) · [Terms](https://getghostless.vercel.app/terms)
