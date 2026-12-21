---
name: add-ats-board
description: Add or update a verified employer in the public ATS catalog.
---

1. Verify the employer's official careers page, provider, exact board slug and public
   HTTPS API endpoint. Do not infer hiring, compensation or region from the name.
2. Edit `feeds/public_index.json` only; wheel builds map it to `jobos/_catalog/`.
   Check `validate_ats_url`, the canonical slug and aliases for collisions. Do not
   expand the host allowlist merely to make a board load.
3. Use synthetic provider payloads for parser, region, date and receipt coverage.
   Update the explicit catalog/alias counts only for verified changes.
4. Run `python -m pytest -q tests/test_jobos.py tests/test_checker.py tests/test_seo.py`.
   Inspect the catalog in a clean wheel. Never seed real-looking jobs to mask an empty feed.
