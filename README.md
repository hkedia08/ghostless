# Ghostless v3 — Zero Ghost Jobs · Live Direct-ATS Job Engine

[![Live App](https://img.shields.io/badge/live%20index-200%2B%20ATS%20boards-0a84ff.svg)](https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io)
[![License: MIT](https://img.shields.io/badge/license-MIT-30d158.svg)](LICENSE)

> **Stop applying to 90-day recycled ghost listings.**
> Ghostless indexes **200+ verified Greenhouse, Ashby, Lever & SmartRecruiters JSON career APIs directly**, runs **Ghost X-Ray** repost-age detection on every role, matches your resume **100% locally in your browser** (zero uploads, zero paywalls), and serves live filtered **RSS alerts** + an **MCP server** for Claude Desktop & Cursor.

**Try Live Now (zero login, zero install, zero PII):**
[ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io](https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io)

---

## Why Ghostless v3?

| Capability | LinkedIn / Indeed | HiringCafe | Jobright | Simplify | **Ghostless v3 (MIT)** |
|---|---|---|---|---|---|
| Direct ATS JSON indexing (no scraper lag) | No | Yes | Partial | Partial | **Yes (200+ verified Greenhouse, Ashby, Lever, SmartRecruiters)** |
| **Ghost X-Ray** (tracks `first_published` vs `updated_at` hidden reposts) | No | Basic age | No | No | **Yes (`FRESH` / `ACTIVE` / `AGING` / `GHOST` + repost count)** |
| **Public `/ghost-index` Company Leaderboard** + shareable report | No | No | No | No | **Yes (grades `A+`–`F`, % fresh, % ghost, median days open)** |
| **Free 100% Browser-Local Resume Matching** (PDF/MD/TXT) | Paywalled | No | $25–$40/mo | Paywalled | **100% Free & Local (zero server upload)** |
| India + US + Europe + Remote high-signal curation | Noisy | US-heavy | US-heavy | US-heavy | **Yes (dedicated India, US, Europe & Remote filters)** |
| **Custom Filtered RSS Feeds** (`/api/feed.xml`) + Webhooks | No | No | Email only | No | **Yes (RSS 2.0 + Slack / Discord / Telegram webhooks)** |
| **Native MCP Server** (`ghostless-mcp`) for Claude / Cursor | No | No | No | No | **Yes (4 tools over stdio JSON-RPC 2.0)** |
| Privacy & Self-Hostable | Tracks you | Closed | Closed | Extension | **Open-source SQLite + FastAPI + Browser `localStorage`** |

---

## Core v3 Features

1. **Live Public Index (`JOBOS_LIVE_INDEX=1`)** — Crawls 200+ live-verified public ATS boards every 6 hours with bounded concurrency and a strict SSRF allowlist (`boards-api.greenhouse.io`, `api.ashbyhq.com`, `api.lever.co`, `api.smartrecruiters.com`). Zero visitor PII ever touches the shared SQLite WAL database; saved roles, applied status, notes, and resume text stay 100% in your browser.
2. **Ghost X-Ray & Public Ghost Index** — Tracks `first_published_at`, `updated_at`, `first_seen_at`, `repost_count`, and `days_open`:
   - **`FRESH`** (`<=3d` open, 0 reposts)
   - **`ACTIVE`** (`4–21d`)
   - **`AGING`** (`22–45d`)
   - **`GHOST`** (`>45d` open **or** hidden repost where `updated_at - first_published_at >= 21d`)
   - Includes a 1-click **"Copy Shareable Ghost Report"** button on the Ghost Index tab.
3. **100% Client-Side Resume Matcher** — Drag & drop `.pdf`, `.md`, or `.txt` (or paste text) to score & rank loaded jobs via pure-JS TF-IDF + skill overlap with **Matched Skills** and **Missing Keywords** chips — never uploaded to any server.
4. **One-Click Referrer Finder & Custom RSS Alerts** — Every card links straight to the employer's direct ATS page plus a targeted LinkedIn people search for engineers/recruiters at that company & city. Subscribe to any active search/location/company filter via `/api/feed.xml?q=...&loc=india&freshness=no_ghost`.
5. **Ghostless MCP Server (`ghostless-mcp`)** — Give your AI assistant direct access to fresh non-ghost openings and company hiring hygiene metrics.

---

## 1-Command Quickstarts

### Run Locally (Python)

```bash
pip install -e ".[dev]"

# Launch Live Public Index (200+ verified ATS boards, zero PII)
ghostless live

# Or launch instant offline synthetic demo
ghostless demo

# Or run full personal local radar + safe Playwright autofill
ghostless init
ghostless doctor
ghostless scan
ghostless serve --host 127.0.0.1 --port 8765
```

### Run with Docker

```bash
# Live Public Index container (JOBOS_LIVE_INDEX=1, port 8765)
docker build -f Dockerfile.demo -t ghostless:v3 .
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

---

## Key API Endpoints

| Endpoint | Description |
|---|---|
| `GET /api/jobs` | Search & filter live openings (`q`, `loc`, `company`, `freshness`, `one_per_company`, `sort`) |
| `GET /api/ghost-index` | Public company ghost & freshness leaderboard (`sort`, `min_jobs`, `q`) |
| `GET /api/feed.xml` | Valid RSS 2.0 XML feed honoring active query/location/company/freshness filters |
| `GET /api/stats/live` & `GET /healthz` | Indexed companies, live/fresh/ghost counts, crawl status & cookieless counters |
| `GET /api/export/csv` | Export filtered roles to CSV |
| `GET /og-image.svg` | Static OpenGraph social preview card |

Set `GHOSTLESS_WEBHOOK_URL` (HTTPS Slack, Discord, Telegram, or JSON webhook) for real-time alerts whenever fresh `HOT` roles drop.

