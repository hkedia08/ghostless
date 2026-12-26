"""Offline synthetic demo seeder for `jobos demo` / `JOBOS_DEMO=1` (zero personal data)."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, UTC

from .db import get_conn, init_db, utc_now
from .ghost_xray import compute_ghost_xray
from .scanner import make_job_hash, score_job

DEMO_COMPANIES = [
    (
        "Stripe",
        "stripe",
        "Tier 1 - Global Fintech",
        "Payments & Infrastructure",
        "₹55L–₹95L",
        "India / Global",
        "https://stripe.com/jobs",
        "greenhouse",
        "India,Global",
        4,
        2,
    ),
    (
        "Databricks",
        "databricks",
        "Tier 1 - Data & AI",
        "Data & AI Platform",
        "₹60L–₹1.1Cr",
        "India / Global",
        "https://databricks.com/company/careers",
        "greenhouse",
        "India,Global",
        3,
        1,
    ),
    (
        "Anthropic",
        "anthropic",
        "Tier 1 - Frontier AI",
        "AI Safety & Research",
        "$220k–$380k",
        "Global / Remote",
        "https://anthropic.com/careers",
        "ashby",
        "Global,Remote",
        2,
        1,
    ),
    (
        "OpenAI",
        "openai",
        "Tier 1 - Frontier AI",
        "AI Infrastructure",
        "$240k–$420k",
        "Global / Hubs",
        "https://openai.com/careers",
        "ashby",
        "Global",
        2,
        0,
    ),
    (
        "Cloudflare",
        "cloudflare",
        "Tier 1 - Cloud Infra",
        "Edge Network & Security",
        "₹45L–₹75L",
        "India / Europe",
        "https://cloudflare.com/careers",
        "greenhouse",
        "India,Europe",
        5,
        1,
    ),
    (
        "Linear",
        "linear",
        "Tier 2 - High-Craft DevTools",
        "Developer Tools",
        "$180k–$260k",
        "Remote",
        "https://linear.app/careers",
        "ashby",
        "Remote",
        1,
        0,
    ),
    (
        "Vercel",
        "vercel",
        "Tier 2 - Cloud Platform",
        "Frontend & Edge Cloud",
        "$190k–$280k",
        "Remote / Global",
        "https://vercel.com/careers",
        "greenhouse",
        "Remote,Global",
        2,
        1,
    ),
    (
        "Rippling",
        "rippling",
        "Tier 2 - SaaS Platform",
        "Workforce Platform",
        "₹45L–₹80L",
        "India",
        "https://rippling.com/careers",
        "lever",
        "India",
        3,
        1,
    ),
    (
        "Supabase",
        "supabase",
        "Tier 2 - Database Infra",
        "Open-Source Postgres",
        "$170k–$240k",
        "Global Remote",
        "https://supabase.com/careers",
        "ashby",
        "Remote",
        1,
        0,
    ),
    (
        "Confluent",
        "confluent",
        "Tier 2 - Streaming Infra",
        "Kafka & Data Streaming",
        "₹42L–₹72L",
        "India / Remote",
        "https://confluent.io/careers",
        "lever",
        "India,Remote",
        2,
        0,
    ),
]

DEMO_JOBS = [
    (
        "Stripe",
        "Senior Backend Software Engineer, Payments Core",
        "Bengaluru, India (Hybrid)",
        "India",
        "greenhouse",
        0,
        "₹65L–₹85L",
    ),
    ("Stripe", "Distributed Systems Engineer, Ledger", "IN-Remote-Hyderabad", "India", "greenhouse", 1, "₹60L–₹80L"),
    (
        "Databricks",
        "Senior Software Engineer - Distributed Storage",
        "Bengaluru, India",
        "India",
        "greenhouse",
        0,
        "₹70L–₹95L",
    ),
    (
        "Databricks",
        "Software Engineer - AI Inference Platform",
        "Hyderabad, India",
        "India",
        "greenhouse",
        2,
        "₹60L–₹85L",
    ),
    (
        "Anthropic",
        "Systems Engineer, Agent Safety Infrastructure",
        "London / Global Remote",
        "Remote",
        "ashby",
        1,
        "$240k–$340k",
    ),
    ("OpenAI", "Software Engineer, Inference Runtime", "Dublin / London", "Europe", "ashby", 2, "$250k–$380k"),
    (
        "Cloudflare",
        "Systems Engineer - Rust / Distributed Edge",
        "Bengaluru, India",
        "India",
        "greenhouse",
        0,
        "₹50L–₹70L",
    ),
    (
        "Cloudflare",
        "Site Reliability Engineer, Core Network",
        "London, UK (Hybrid)",
        "Europe",
        "greenhouse",
        5,
        "£110k–£145k",
    ),
    ("Linear", "Senior Backend Engineer, Sync Engine", "Global Remote", "Remote", "ashby", 1, "$200k–$250k"),
    (
        "Vercel",
        "Platform Engineer, Build Infrastructure",
        "Remote (Worldwide)",
        "Remote",
        "greenhouse",
        3,
        "$195k–$255k",
    ),
    ("Rippling", "Software Engineer II - Backend Platform", "Bengaluru, India", "India", "lever", 1, "₹48L–₹68L"),
    ("Supabase", "Database Systems Engineer (Postgres / Go)", "Anywhere (Remote)", "Remote", "ashby", 0, "$185k–$230k"),
    (
        "Confluent",
        "Senior Distributed Systems Engineer, Kafka",
        "Bengaluru, India (Remote)",
        "India",
        "lever",
        4,
        "₹50L–₹72L",
    ),
    # Intentional stale/ghost job example so visitors can test the "No Ghost 30d+" filter
    ("Confluent", "Cloud Platform Engineer (Evergreen Repost)", "Bengaluru, India", "India", "lever", 48, "₹42L–₹58L"),
]


def seed_demo_db() -> dict:
    """Populate the active SQLite DB with realistic zero-PII synthetic data."""
    init_db()
    with closing(get_conn()) as conn, conn:
        return _insert_demo_rows(conn)


def _insert_demo_rows(conn) -> dict:
    cur = conn.cursor()
    now = utc_now()
    today = datetime.now(UTC)

    comp_map: dict[str, dict] = {}
    for row in DEMO_COMPANIES:
        name, norm, tier, domain, comp_band, market, url, ats, regions, conns, recs = row
        cur.execute(
            """
            INSERT OR REPLACE INTO companies
            (name, norm_name, tier, domain, comp_band, market, career_url, ats_type, regions, conns, recs, tracker_status, health_ok, last_checked_at, jobs_found, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Not Applied', 1, ?, 0, ?)
            """,
            (name, norm, tier, domain, comp_band, market, url, ats, regions, conns, recs, now, now),
        )
        comp_map[name] = {"name": name, "tier": tier, "conns": conns, "recs": recs}

    inserted = 0
    hot = 0
    for company_name, title, loc, region, ats, age_days, salary in DEMO_JOBS:
        comp = comp_map[company_name]
        score, label, lane, wmode, reasons = score_job(comp, title, loc, ats, age_days=age_days, prefs={})
        if score < 0:
            continue
        pub_dt = today - timedelta(days=age_days)
        posted_dt = pub_dt.strftime("%Y-%m-%d")
        first_pub_iso = pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        # For the 48-day-old evergreen listing, simulate a hidden repost updated today
        upd_iso = today.strftime("%Y-%m-%dT%H:%M:%SZ") if age_days >= 45 else first_pub_iso
        xray = compute_ghost_xray(first_pub_iso, upd_iso, now, age_days_fallback=age_days, now=today)
        job_url = f"https://example.com/demo-jobs/{company_name.lower()}/{inserted + 1}"
        jhash = make_job_hash(company_name, title, job_url)
        snippet = f"{title} at {company_name} ({loc}). Core focus: distributed systems, backend APIs, Python, Go, Kubernetes, PostgreSQL, cloud infrastructure, and production reliability."
        cur.execute(
            """
            INSERT OR REPLACE INTO jobs
            (job_hash, company_name, tier, ats_type, title, location, region, url, posted_at,
             first_published_at, updated_at, first_seen_at, last_seen_at,
             fit_score, fit_label, apply_lane, status, is_new_this_run,
             age_days, days_open, repost_count, freshness_tier, ghost_reason,
             work_mode, fit_reasons, salary_text, department, description_snippet)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Engineering', ?)
            """,
            (
                jhash,
                company_name,
                comp["tier"],
                ats,
                title,
                loc,
                region,
                job_url,
                posted_dt,
                xray["first_published_at"],
                xray["updated_at"],
                now,
                now,
                score,
                label,
                lane,
                1 if age_days <= 2 else 0,
                age_days,
                xray["days_open"],
                1 if xray["is_hidden_repost"] else xray["repost_count"],
                xray["freshness_tier"],
                xray["ghost_reason"],
                wmode,
                reasons,
                salary,
                snippet,
            ),
        )
        inserted += 1
        if label == "HOT":
            hot += 1

    cur.execute(
        """
        UPDATE companies
        SET jobs_found = (SELECT COUNT(*) FROM jobs WHERE jobs.company_name = companies.name AND jobs.status = 'NEW')
        """
    )
    cur.execute(
        """
        INSERT INTO runs (run_type, started_at, finished_at, duration_sec, companies_scanned, feeds_ok, feeds_err, total_jobs, new_jobs, hot_jobs, applied_count)
        VALUES ('demo_seed', ?, ?, 0.2, ?, ?, 0, ?, ?, ?, 0)
        """,
        (now, now, len(DEMO_COMPANIES), len(DEMO_COMPANIES), inserted, inserted, hot),
    )
    return {"companies": len(DEMO_COMPANIES), "jobs": inserted, "hot": hot}
