# Ghostless — Zero Ghost Jobs · Direct ATS Radar

[![Live Demo](https://img.shields.io/badge/live%20demo-Azure%20Container%20Apps-0078D4.svg)](https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io)

**Live Zero-PII Demo (always-warm, zero login):** [ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io](https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io) — hosted on Azure Container Apps (`minReplicas=1`, auto-scaling up to `5` replicas).

**Ghostless** scans **1,300+ company career APIs directly** (Greenhouse, Ashby, Lever, SmartRecruiters, Workday, Workable) — killing 30+ day ghost reposts using original `first_published` timestamps, matching your own 1st-degree referral contacts, firing real-time Slack/Discord/Telegram alerts, and safely pre-filling standard ATS forms.

## Why Ghostless?

| Feature | LinkedIn / Indeed | HiringCafe | Jobright / Simplify | **Ghostless (MIT)** |
|---|---|---|---|---|
| Reads direct ATS (`first_published`) | No (repost spam) | Partial | Partial | **Yes (Greenhouse, Ashby, Lever, Workday, SmartRecruiters)** |
| Ghost-job 30d+ filter | No | Yes | Limited | **Yes (default ON)** |
| Local-first & zero paywall | No | Hosted | $20–$40/mo | **100% Free, Local SQLite + FastAPI** |
| Real-time Slack/Discord/Telegram alerts | No | Beta | Email only | **Yes (built-in HTTPS webhooks)** |
| Custom role/skill scoring | No | Fixed | Black-box AI | **Editable in UI (`Prefs`) & `profile.json`** |
| Safe CAPTCHA-aware ATS autofill | No | No | Extension | **Yes (Playwright dry-run default)** |

## Quickstart

```bash
# 1. Install
pip install -e ".[dev]"

# 2. Try the instant zero-PII synthetic demo in your browser
ghostless demo

# 3. Or initialize your own private local profile & run diagnostics
ghostless init
ghostless doctor
ghostless scan
ghostless serve --host 127.0.0.1 --port 8765
```

Set `GHOSTLESS_WEBHOOK_URL` (HTTPS Slack, Discord, Telegram, or JSON webhook) to get instant alerts whenever `Fresh ≤24h HOT` roles drop.

### Docker Compose

```bash
docker compose up --build
```
