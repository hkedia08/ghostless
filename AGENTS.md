# Ghostless contributor guide

Work from the repository root. Use Python 3.12 for parity with CI. Keep changes local
until the maintainer explicitly authorizes publication or deployment.

## Ownership map

| Area | Start here |
| --- | --- |
| CLI and optional features | `jobos/cli.py`, `pyproject.toml`, `requirements*.txt` |
| Public crawl and persistence | `feeds/public_index.json`, `jobos/live_index.py`, `jobos/db.py` |
| ATS parsing, local scans and scoring | `jobos/scanner.py`, `jobos/bootstrap.py`, `jobos/ghost_xray.py` |
| API, search, RSS, policy | `jobos/server.py`, `jobos/http_policy.py` |
| HTML, snapshots, cards and receipts | `jobos/ui/`, `jobos/seo.py`, `jobos/cards.py`, `jobos/checker.py` |
| Scout, skills and read-only MCP | `jobos/scout.py`, `jobos/skill_lexicon.json`, `jobos/mcp_server.py` |
| Optional identity, Workspace and commerce | `jobos/saas/`, `docs/accounts.md` |
| Regression gates | `tests/`, `.github/workflows/ci.yml` |

Read [the data dictionary](docs/data-dictionary.md) before changing ordering, date
evidence or public counts. Use the scoped runbooks in [.github/skills/](.github/skills/):
`add-ats-board`, `debug-crawl-failure`, `verify-mcp-contract`.

## Local checks

Install in a disposable virtual environment when needed:

```sh
python -m pip install -e ".[dev,saas,apply]"
python -m playwright install chromium
```

Use `python -m playwright install --with-deps chromium` on a fresh Linux CI runner.

```sh
python -m ruff check jobos api tests
python -m pytest -q tests/test_crawl_simulation.py tests/test_mcp_hardening.py tests/test_search_eval.py -s
python -m pytest -q tests/test_security_hardening.py -k "not postgres"
python -m pytest -q tests/test_saved_searches.py tests/test_accounts_browser.py tests/test_seo_browser.py
python -m pytest -q
```

Postgres 16 contract (PowerShell, throwaway job-local instance only):

```powershell
$env:SAAS_TEST_POSTGRES_URL = "postgresql://postgres@localhost:5432/ghostless_test"
python -m pytest -q tests/test_accounts.py tests/test_commerce.py tests/test_security_hardening.py -k postgres
```

The contract drops tables. Never point it at shared, personal or production data.
Without this variable the Postgres cases skip. Without Playwright or account dependencies
browser/account modules can skip. Report actual counts, skips and the runner used.

## Non-negotiable invariants

- ATS timestamps are signals, not evidence of deception, closure or active hiring.
  `first_seen_at != first_published_at`. Preserve unknowns; never invent a date or job.
- Only an authoritative, complete fetch can close jobs. Keep failed boards and their
  last observations. Do not substitute demo listings or make real calls in tests.
- Keep public ATS requests on the HTTPS allowlist. Never fetch pasted URLs.
  For self-hosted discovery use validated destinations, DNS pinning, verified TLS,
  disabled redirects and no environment proxies.
- Require Origin on protected writes, plus CSRF for Workspace. Never relax issuer,
  audience, nonce, state, PKCE or cookie checks. Keep consent separate from quotas.
- Keep HTML scripts nonce-bound. No inline HTML handlers, eval, third-party scripts
  or fonts. Sandbox SVGs with `default-src 'none'; style-src 'unsafe-inline'; sandbox`.
  Escape untrusted HTML, JSON-LD, XML and spreadsheet text in their own contexts.
- Guest resume matching stays local. No identity details, tokens, private notes,
  search terms or provider responses in metrics and logs. Never send applications.
- Preserve all six MCP tool names and input schemas, the README registry marker,
  post-install catalog and skill resources, and guest-only installs.
- Keep frozen eval labels independent of ranker changes. Do not lower thresholds
  or edit judgments to make a change pass.
- Use only the maintainer-approved personal Git identity for this side project,
  never work credentials or a work email. Confirm the author and committer before
  committing. Do not add attribution trailers against the maintainer's instructions.
