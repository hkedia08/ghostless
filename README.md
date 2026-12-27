# Ghostless

**[Search jobs](https://getghostless.vercel.app/)** · [Check a listing](https://getghostless.vercel.app/check) · [Internships](https://getghostless.vercel.app/internships)

**Updated today doesn’t mean posted today.** Compare the employer’s posting and
update dates with the last time Ghostless verified the listing in the feed.
Search the hosted site without installing anything, signing in or sharing a résumé.

**Try it offline** in a Python 3.11+ virtual environment:

```sh
pip install ghostless
ghostless demo
```

Open `http://127.0.0.1:8765` for sample jobs. To index real employer feeds
instead, stop the demo with `Ctrl+C` and run `ghostless live`.

![Discover shows filtered roles beside the selected job’s posting date, ATS update and last feed check](https://raw.githubusercontent.com/hkedia08/ghostless/main/docs/assets/ghostless-discover-3.3.0.jpg)

*Discover in [Ghostless 3.3.0](https://github.com/hkedia08/ghostless/releases/tag/v3.3.0). The jobs, dates and pay shown are illustrative.*

The hosted site, the [Python package](https://pypi.org/project/ghostless/) ([latest release](https://github.com/hkedia08/ghostless/releases/latest))
and this `main` branch update separately, so their features can differ.
For example, an older hosted build can include listings in **Fresh** that the
latest feed check did not confirm. To try the current source locally with sample
data, run `pip install "git+https://github.com/hkedia08/ghostless.git"` and then
`ghostless demo`. To see whether a host serves your installed version, run
`ghostless release-check https://getghostless.vercel.app`
([what it checks](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md#release-gate)).

## Find a job and check its history

1. Try [engineer Hyderabad](https://getghostless.vercel.app/?q=engineer%20Hyderabad&loc=india).
   Choose **1 per company** for variety or leave it off to see every match.
2. Open **Date evidence** (or **Dates** on a phone). A role posted on May 2
   and updated on May 20 still has a May 2 posting date.
   **First observed by Ghostless** tells you when we found it.
3. Choose **Save** to keep a role in [Tracker](https://github.com/hkedia08/ghostless/blob/main/docs/job-search.md#application-tracker).
   Add a follow-up date or record an interview there. **Save this search**
   keeps your filters instead, so you can rerun them later.
4. Use **Direct Apply** to open the employer’s listing. Check the job ID, pay
   and availability there. Ghostless never submits an application for you.

Missing dates stay unknown. A failed check can leave an earlier listing visible.
Neither a date nor a feed check proves that a team is hiring or that a job is fake.
[How to read the date signals](https://github.com/hkedia08/ghostless/blob/main/docs/data-dictionary.md#inventory-and-date-evidence)

## Discovery filters

Filter by experience or disclosed annual pay, exclude companies and keywords,
or hide roles you’ve viewed, saved or applied to. A strict filter can miss a role
if the employer omits that information. [See filter examples and limits](https://github.com/hkedia08/ghostless/blob/main/docs/job-search.md#discovery-filters).

The [catalog](https://github.com/hkedia08/ghostless/blob/main/feeds/public_index.json) lists 314 employers:
313 automated feeds on Greenhouse, Ashby, Lever, SmartRecruiters and Workday,
plus a [careers link for Coursera](https://careers.coursera.com/jobs/search/careers). A listed feed isn’t
guaranteed to work: any board can fail or return partial results on a given crawl.
[Index status (JSON)](https://getghostless.vercel.app/healthz) · [Browse companies](https://getghostless.vercel.app/companies) · [Browse by region](https://getghostless.vercel.app/jobs) · [View the listing-age report](https://getghostless.vercel.app/report)

## What stays in your browser

**Matches** compares résumé keywords locally. As a guest on the live index,
your tracked roles, notes, résumé versions and saved searches stay in your
browser profile. Anyone using the same profile can read them.

An optional [Workspace](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md) syncs roles and notes
you save while signed in. Signing in doesn’t import guest data. Email alerts
require separate confirmation. [Privacy](https://getghostless.vercel.app/privacy) · [Terms](https://getghostless.vercel.app/terms) · [Pricing](https://getghostless.vercel.app/pricing)

## Guides and tools

- Repeat a search with [Career Scout](https://github.com/hkedia08/ghostless/blob/main/docs/job-search.md#career-scout) or [subscribe via RSS](https://github.com/hkedia08/ghostless/blob/main/docs/job-search.md#scout-rss-feed).
- Save listings with the [Chrome and Edge extension](https://github.com/hkedia08/ghostless/blob/main/extension/README.md) (load it unpacked from this repository) and import them into Tracker.
- Run Ghostless with the [Python CLI](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#python-and-cli) or [Docker](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#docker).
- Query the [HTTP API](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#http-api) or connect `ghostless-mcp` for [six read-only tools](https://github.com/hkedia08/ghostless/blob/main/docs/reference.md#mcp-setup).
- [Host your own index](https://github.com/hkedia08/ghostless/blob/main/docs/operations.md) and review the [upgrade and rollback checks](https://github.com/hkedia08/ghostless/blob/main/docs/accounts.md#live-replica-transition).

## Contributing

Read the [contributor guide](https://github.com/hkedia08/ghostless/blob/main/AGENTS.md) for setup and checks.
[Report an issue](https://github.com/hkedia08/ghostless/issues) with a reproducible example, not a real résumé,
personal notes or account details. [MIT license](https://github.com/hkedia08/ghostless/blob/main/LICENSE)

<!-- mcp-name: io.github.hkedia08/ghostless -->
