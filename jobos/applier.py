import json
from pathlib import Path
from datetime import datetime
import openpyxl
from .db import get_conn, utc_now, ROOT_DIR, TRACKER_XLSX

PROFILE_PATH = ROOT_DIR / "jobos" / "profile.json"


def load_profile() -> dict:
    return json.load(open(PROFILE_PATH, encoding="utf-8"))


def append_to_job_tracker(company: str, title: str, location: str, url: str, status: str = "Applied") -> None:
    """Append newly auto-applied job directly to the configured Excel tracker."""
    if not TRACKER_XLSX.exists():
        return
    wb = openpyxl.load_workbook(TRACKER_XLSX)
    ws = wb["Applications"]
    next_row = ws.max_row + 1
    next_num = next_row - 1
    today = datetime.now().strftime("%Y-%m-%d")
    ws.cell(row=next_row, column=1, value=next_num)
    fields = [(2, company), (3, title), (5, location), (8, status)]
    if ws.max_column >= 9:
        fields.append((9, url))
    for column, value in fields:
        text = str(value or "")
        if text.lstrip().startswith(("=", "+", "-", "@")):
            text = "'" + text
        cell = ws.cell(row=next_row, column=column, value=text)
        cell.data_type = "s"
    ws.cell(row=next_row, column=4, value="")
    ws.cell(row=next_row, column=6, value="JobOS Auto-Apply")
    ws.cell(row=next_row, column=7, value=today)
    wb.save(TRACKER_XLSX)
    wb.close()


async def fill_ats_form(page, ats_type: str, url: str, profile: dict, live: bool) -> tuple[str, str]:
    """Safely fills Greenhouse / Ashby / Lever application forms. Pauses/skips on CAPTCHA."""
    await page.goto(url, wait_until="domcontentloaded", timeout=25000)
    await page.wait_for_timeout(1500)

    # Check for CAPTCHA / Cloudflare challenge
    body_text = (await page.inner_text("body")).lower()
    if any(k in body_text for k in ["verify you are human", "cloudflare", "hcaptcha", "recaptcha"]):
        return ("CAPTCHA_BLOCKED", "Skipped due to anti-bot CAPTCHA")

    # Click Apply button if on job description page (Lever / Ashby)
    if ats_type in ("lever", "ashby"):
        for sel in ["a:has-text('Apply for this job')", "button:has-text('Apply')", "a:has-text('Apply')"]:
            btn = page.locator(sel).first
            if await btn.count() > 0 and await btn.is_visible():
                try:
                    await btn.click(timeout=3000)
                    await page.wait_for_timeout(1200)
                    break
                except Exception:
                    pass

    filled = 0
    field_map = [
        (
            ["input[name*='first_name' i]", "input[id*='first_name' i]", "input[autocomplete='given-name']"],
            profile["first_name"],
        ),
        (
            ["input[name*='last_name' i]", "input[id*='last_name' i]", "input[autocomplete='family-name']"],
            profile["last_name"],
        ),
        (["input[name='name' i]", "input[placeholder*='Full name' i]"], profile["full_name"]),
        (["input[type='email']", "input[name*='email' i]", "input[id*='email' i]"], profile["email"]),
        (["input[type='tel']", "input[name*='phone' i]", "input[id*='phone' i]"], profile["phone"]),
        (["input[name*='linkedin' i]", "input[placeholder*='LinkedIn' i]"], profile["linkedin"]),
        (["input[name*='github' i]", "input[placeholder*='GitHub' i]"], profile["github"]),
        (["input[name*='org' i]", "input[name*='company' i]"], profile["current_company"]),
        (["input[name*='location' i]", "input[placeholder*='City' i]"], profile["location"]),
    ]

    for selectors, val in field_map:
        for sel in selectors:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                try:
                    await loc.fill(val, timeout=2000)
                    filled += 1
                    break
                except Exception:
                    pass

    # Upload resume PDF
    resume_path = profile["resume_default"]
    file_input = page.locator("input[type='file']").first
    if await file_input.count() > 0 and Path(resume_path).exists():
        try:
            await file_input.set_input_files(resume_path, timeout=4000)
            filled += 1
        except Exception:
            pass

    if filled < 2:
        return ("MANUAL_NEEDED", f"Only {filled} standard fields detected — needs manual form")

    if not live:
        return ("DRY_RUN_OK", f"Filled {filled} fields cleanly (dry-run, not submitted)")

    # Live submit only if no CAPTCHA iframe visible
    if await page.locator("iframe[src*='captcha' i], iframe[src*='turnstile' i]").count() > 0:
        return ("CAPTCHA_BLOCKED", f"Filled {filled} fields but CAPTCHA present — paused")

    for sel in [
        "button[type='submit']",
        "input[type='submit']",
        "button:has-text('Submit Application')",
        "button:has-text('Submit')",
    ]:
        btn = page.locator(sel).first
        if await btn.count() > 0 and await btn.is_visible():
            try:
                await btn.click(timeout=5000)
                await page.wait_for_timeout(2500)
                return ("APPLIED", f"Auto-submitted ({filled} fields)")
            except Exception as e:
                return ("FAILED", f"Submit click error: {str(e)[:80]}")
    return ("MANUAL_NEEDED", f"Filled {filled} fields — submit button not matched")


async def run_auto_apply(limit: int = 5, live: bool = False, min_score: int = 70) -> dict:
    from playwright.async_api import async_playwright

    profile = load_profile()
    skip_statuses = set(profile.get("safety", {}).get("skip_if_tracker_status_in", []))
    max_cap = min(limit, int(profile.get("safety", {}).get("max_daily_auto_apply", 15)))

    conn = get_conn()
    cur = conn.cursor()

    # Fetch top eligible AUTO_FORM jobs not yet applied & whose company is untouched in tracker
    candidates = cur.execute(
        """
        SELECT j.job_hash, j.company_name, j.title, j.location, j.url, j.ats_type, j.fit_score, c.tracker_status
        FROM jobs j
        JOIN companies c ON c.name = j.company_name
        WHERE j.apply_lane = 'AUTO_FORM'
          AND j.status = 'NEW'
          AND j.fit_score >= ?
          AND j.ats_type IN ('greenhouse', 'ashby', 'lever')
          AND j.job_hash NOT IN (SELECT job_hash FROM applications)
        ORDER BY j.fit_score DESC, j.first_seen_at DESC
        LIMIT 80
    """,
        (min_score,),
    ).fetchall()

    queue = []
    seen_companies = set()
    for row in candidates:
        r = dict(row)
        if r["tracker_status"] in skip_statuses:
            continue
        if r["company_name"] in seen_companies:
            continue  # max 1 application per company per run
        seen_companies.add(r["company_name"])
        queue.append(r)
        if len(queue) >= max_cap:
            break

    if not queue:
        conn.close()
        return {"mode": "LIVE" if live else "DRY_RUN", "attempted": 0, "applied": 0, "results": []}

    print(f"[Applier] Mode={'LIVE' if live else 'DRY-RUN'} | Queue={len(queue)} jobs (min_score={min_score})")
    results = []
    applied_cnt = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()

        for item in queue:
            try:
                st, note = await fill_ats_form(page, item["ats_type"], item["url"], profile, live=live)
            except Exception as e:
                st, note = ("FAILED", str(e)[:100])

            now = utc_now()
            results.append({"company": item["company_name"], "title": item["title"], "status": st, "note": note})
            print(f"  -> {item['company_name']:22s} | {item['title'][:36]:36s} | {st} ({note})")

            if live and st == "APPLIED":
                applied_cnt += 1
                cur.execute(
                    """
                    INSERT OR REPLACE INTO applications (job_hash, company_name, title, url, applied_at, lane, resume_path, status, notes)
                    VALUES (?, ?, ?, ?, ?, 'AUTO_FORM', ?, 'APPLIED', ?)
                """,
                    (
                        item["job_hash"],
                        item["company_name"],
                        item["title"],
                        item["url"],
                        now,
                        profile["resume_default"],
                        note,
                    ),
                )
                cur.execute("UPDATE jobs SET status='APPLIED' WHERE job_hash=?", (item["job_hash"],))
                cur.execute("UPDATE companies SET tracker_status='Applied' WHERE name=?", (item["company_name"],))
                try:
                    append_to_job_tracker(item["company_name"], item["title"], item["location"], item["url"], "Applied")
                except Exception:
                    pass

        await browser.close()

    conn.commit()
    conn.close()
    return {"mode": "LIVE" if live else "DRY_RUN", "attempted": len(queue), "applied": applied_cnt, "results": results}
