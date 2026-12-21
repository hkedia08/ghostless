---
name: debug-crawl-failure
description: Diagnose a partial or failed Ghostless crawl without losing prior observations.
---

1. Read `/healthz` and compare `indexing.by_ats`, last good timestamps, retry counts,
   parse errors and cooldowns. A skipped feed is not an empty feed.
2. Separate provider failures from catalog validation, response-size limits and SQLite
   transaction failures. Do not log raw provider bodies or private URLs.
3. Reproduce with an isolated `JOBOS_DB_PATH`, `JOBOS_DISABLE_SCHEDULER=1`, an
   HTTPX mock transport and a fake clock. Run `python -m pytest -q tests/test_crawl_simulation.py`.
4. Confirm a healthy provider still publishes, failed boards retain prior rows, and
   the next good crawl recovers without duplicates. Never clear the database to recover.
