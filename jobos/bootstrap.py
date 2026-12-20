import asyncio
import ipaddress
import json
import logging
import re
import glob
import time
from urllib.parse import urlparse, urlsplit
import httpx
import openpyxl
from .db import init_db, get_conn, utc_now, ROOT_DIR, MASTER_XLSX, LINKEDIN_XLSX
from . import scout_ai

logger = logging.getLogger(__name__)


def career_host(url: str) -> str:
    """Only unambiguous DNS names on the standard HTTPS port are career destinations."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.netloc.lower() not in {host, host + ":443"}
                or not re.fullmatch(r"(?:[a-zA-Z0-9][a-zA-Z0-9-]{0,62}\.)+[a-zA-Z]{2,63}", host)
                or host.endswith(".localhost") or re.search(r"[\s\\\x00-\x1f\x7f]", url)):
            return ""
        return host
    except ValueError:
        return ""


async def public_address(host: str) -> str:
    pinned = await asyncio.to_thread(scout_ai.resolve_pinned, host, 443)
    address = ipaddress.ip_address(pinned[0][1][0])
    if not address.is_global or address.is_multicast:
        raise ValueError("Non-public career destination")
    return str(address)


async def pinned_request(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> httpx.Response:
    host = career_host(url)
    if not host or client.trust_env:
        raise ValueError("Career feeds require public HTTPS and a direct client")
    target = httpx.URL(url).copy_with(host=await public_address(host))
    return await client.request(method, target, headers={"Host": host, "Connection": "close"},
                                extensions={"sni_hostname": host}, follow_redirects=False, **kwargs)


def norm_name(s: str) -> str:
    s = str(s or "").lower().strip()
    s = re.sub(r"\(.*?\)", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def detect_ats_from_url(url: str) -> tuple[str, dict | None]:
    u = str(url or "").strip()
    host = career_host(u)
    if not host:
        return "portal_only", None
    path = urlsplit(u).path
    for kind, hosts, prefix, template in (
        ("greenhouse", {"boards.greenhouse.io", "job-boards.greenhouse.io", "boards-api.greenhouse.io"},
         "/v1/boards/", "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=false"),
        ("ashby", {"jobs.ashbyhq.com", "api.ashbyhq.com"}, "/posting-api/job-board/", "https://api.ashbyhq.com/posting-api/job-board/{}"),
        ("lever", {"jobs.lever.co", "api.lever.co"}, "/v0/postings/", "https://api.lever.co/v0/postings/{}?mode=json"),
        ("smartrecruiters", {"jobs.smartrecruiters.com", "careers.smartrecruiters.com", "api.smartrecruiters.com"},
         "/v1/companies/", "https://api.smartrecruiters.com/v1/companies/{}/postings"),
        ("workable", {"apply.workable.com"}, "/api/v3/accounts/", "https://apply.workable.com/api/v3/accounts/{}/jobs"),
    ):
        if host in hosts:
            slug = path.removeprefix(prefix).removeprefix("/").split("/")[0]
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", slug):
                return kind, {"type": kind, "slug": slug, "url": template.format(slug)}
    if host.endswith(".myworkdayjobs.com"):
        if path.startswith("/wday/cxs/"):
            return "workday", {"type": "workday", "url": u}
        m = re.match(r"([a-zA-Z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)", host + path)
        if m:
            tenant, wd, site = m.group(1), m.group(2), m.group(3)
            cxs = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
            return "workday", {
                "type": "workday",
                "method": "POST",
                "body": {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""},
                "url": cxs,
            }
    if host.endswith(".oraclecloud.com") and path.startswith("/hcmRestApi/"):
        return "oracle_hcm", {"type": "oracle_hcm", "url": u}
    if host == "higher.gs.com" and path == "/api/v1/graphql":
        return "goldman", {"type": "goldman", "url": u}
    if host in {"atlassian.com", "www.atlassian.com"} and path == "/endpoint/careers/listings":
        return "atlassian", {"type": "atlassian", "url": u}
    if host in {"google.com", "www.google.com"} and path == "/about/careers/applications/jobs/feed.xml":
        return "google_xml", {"type": "google_xml", "url": u}
    return "portal_only", None


def sync_master_and_existing_feeds() -> dict:
    """Ingest all 1,310 pure targets from Master Excel + 337 verified feeds from scripts/careers*.json."""
    init_db()
    conn = get_conn()
    cur = conn.cursor()
    now = utc_now()

    # 1. Load Master Excel
    wb = openpyxl.load_workbook(MASTER_XLSX, read_only=True)
    ws = wb["All Master (Classified)"]
    rows = list(ws.iter_rows(values_only=True))[1:]
    wb.close()

    master_by_norm = {}
    for r in rows:
        name = str(r[1] or "").strip()
        if not name:
            continue
        nn = norm_name(name)
        tier = str(r[2] or "")
        domain = str(r[3] or "")
        comp_band = str(r[4] or "")
        market = str(r[5] or "")
        conns = int(r[7] or 0)
        recs = int(r[8] or 0)
        tracker_status = str(r[9] or "Not Applied")
        career_url = str(r[10] or "")
        top_contacts = str(r[11] or "")
        first_li_url = str(r[12] or "")

        ats_type, cfg = detect_ats_from_url(career_url)
        configs = [cfg] if cfg else []

        existing = cur.execute(
            "SELECT id, ats_type, ats_configs_json, regions FROM companies WHERE name = ?", (name,)
        ).fetchone()
        if existing is None:
            cur.execute(
                """
                INSERT INTO companies (
                    name, norm_name, tier, domain, comp_band, market, career_url,
                    ats_type, ats_configs_json, regions, conns, recs, top_contacts,
                    first_li_url, tracker_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    name,
                    nn,
                    tier,
                    domain,
                    comp_band,
                    market,
                    career_url,
                    ats_type,
                    json.dumps(configs),
                    "",
                    conns,
                    recs,
                    top_contacts,
                    first_li_url,
                    tracker_status,
                    now,
                ),
            )
        else:
            # Preserve already-discovered ATS configs if present
            cur.execute(
                """
                UPDATE companies
                SET tier=?, domain=?, comp_band=?, market=?, career_url=?,
                    conns=?, recs=?, top_contacts=?, first_li_url=?, tracker_status=?, updated_at=?
                WHERE name=?
            """,
                (
                    tier,
                    domain,
                    comp_band,
                    market,
                    career_url,
                    conns,
                    recs,
                    top_contacts,
                    first_li_url,
                    tracker_status,
                    now,
                    name,
                ),
            )
        master_by_norm[nn] = name

    # 2. Import all 337 verified feeds from scripts/careers*.json
    region_map = {
        "careers.json": "India",
        "careers_europe.json": "Europe",
        "careers_global.json": "Global",
        "careers_us.json": "US",
        "careers_remote.json": "Remote",
    }
    feeds_by_norm: dict[str, list[dict]] = {}
    regions_by_norm: dict[str, set[str]] = {}

    skip_company = ""
    prof_path = ROOT_DIR / "jobos" / "profile.json"
    if prof_path.exists():
        try:
            skip_company = (
                str(json.loads(prof_path.read_text(encoding="utf-8")).get("current_company", "")).strip().lower()
            )
        except Exception:
            skip_company = ""

    feed_files = sorted(glob.glob(str(ROOT_DIR / "feeds" / "careers*.json"))) or sorted(
        glob.glob(str(ROOT_DIR / "scripts" / "careers*.json"))
    )
    for fpath in feed_files:
        fname = fpath.split("\\")[-1]
        region = region_map.get(fname, "Global")
        data = json.load(open(fpath, encoding="utf-8-sig"))
        for src in data.get("sources", []):
            cname = str(src.get("name", "")).strip()
            if not cname or (skip_company and skip_company in cname.lower()):
                continue
            nn = norm_name(cname)
            # Strip region suffixes like "Databricks (EU)" -> "Databricks"
            if nn not in master_by_norm:
                cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", cname).strip()
                nn2 = norm_name(cleaned)
                if nn2 in master_by_norm:
                    nn = nn2
            if nn not in master_by_norm:
                continue
            ats_type, base_cfg = detect_ats_from_url(src.get("url", ""))
            cfg = dict(src)
            cfg["type"] = ats_type if ats_type != "portal_only" else "workday"
            cfg["region"] = region
            feeds_by_norm.setdefault(nn, []).append(cfg)
            regions_by_norm.setdefault(nn, set()).add(region)

    imported_companies = 0
    for nn, cfgs in feeds_by_norm.items():
        cname = master_by_norm[nn]
        primary_type = cfgs[0].get("type", "workday")
        regs = ", ".join(sorted(regions_by_norm.get(nn, set())))
        # Deduplicate configs by (url, region)
        seen_u = set()
        uniq_cfgs = []
        for c in cfgs:
            k = (c.get("url", ""), c.get("region", ""), json.dumps(c.get("body", ""), sort_keys=True))
            if k not in seen_u:
                seen_u.add(k)
                uniq_cfgs.append(c)
        cur.execute(
            """
            UPDATE companies SET ats_type=?, ats_configs_json=?, regions=?, updated_at=?
            WHERE name=?
        """,
            (primary_type, json.dumps(uniq_cfgs), regs, now, cname),
        )
        imported_companies += 1

    conn.commit()
    total = cur.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    api_cnt = cur.execute("SELECT COUNT(*) FROM companies WHERE ats_type != 'portal_only'").fetchone()[0]
    conn.close()
    contacts_synced = sync_contacts()
    return {
        "total_companies": total,
        "imported_from_careers_json": imported_companies,
        "api_companies": api_cnt,
        "contacts_synced": contacts_synced,
    }


def sync_contacts() -> int:
    """Ingest all 1st-degree LinkedIn connections into normalized contacts table mapped to canonical company names."""
    if not LINKEDIN_XLSX.exists():
        return 0
    conn = get_conn()
    cur = conn.cursor()
    # Build lookup from norm_name -> canonical company name
    comp_lookup = {r["norm_name"]: r["name"] for r in cur.execute("SELECT name, norm_name FROM companies").fetchall()}

    wb = openpyxl.load_workbook(LINKEDIN_XLSX, read_only=True)
    ws = wb["All Connections"]
    rows = list(ws.iter_rows(values_only=True))[1:]
    wb.close()

    cur.execute("DELETE FROM contacts")
    inserted = 0
    leader_kw = (
        "recruiter",
        "talent",
        "hiring",
        "hr",
        "manager",
        "director",
        "vp",
        "founder",
        "co-founder",
        "cto",
        "ceo",
        "head of",
        "staff",
        "principal",
    )

    for r in rows:
        full_name = str(r[1] or "").strip()
        raw_comp = str(r[2] or "").strip()
        category = str(r[3] or "").strip()
        headline = str(r[4] or "").strip()
        li_url = str(r[5] or "").strip()
        if not full_name or not raw_comp or raw_comp == "-":
            continue
        nc = norm_name(raw_comp)
        if not nc:
            continue
        canon_comp = comp_lookup.get(nc, raw_comp)
        low_meta = (category + " " + headline).lower()
        is_leader = 1 if any(k in low_meta for k in leader_kw) else 0
        cur.execute(
            """
            INSERT INTO contacts (company_name, norm_company, full_name, category, headline, linkedin_url, is_hiring_leader)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
            (canon_comp, nc, full_name, category, headline, li_url, is_leader),
        )
        inserted += 1

    conn.commit()
    conn.close()
    return inserted


def generate_slugs(name: str, career_url: str) -> list[str]:
    base = re.sub(r"\(.*?\)", "", name).strip()
    base_clean = re.sub(
        r"\b(inc|ltd|pvt|private|limited|corp|corporation|llc|technologies|technology|group|solutions|services|labs|india)\b",
        "",
        base,
        flags=re.I,
    ).strip()
    slugs = []
    for cand in [base, base_clean]:
        if not cand:
            continue
        s1 = re.sub(r"[^a-z0-9]", "", cand.lower())
        s2 = re.sub(r"[^a-z0-9]+", "-", cand.lower()).strip("-")
        for s in (s1, s2):
            if s and len(s) >= 2 and s not in slugs:
                slugs.append(s)
    # Also extract domain root from career_url if not google search
    if career_url and "google.com/search" not in career_url and "linkedin.com" not in career_url:
        try:
            host = urlparse(career_url).netloc.lower()
            host = re.sub(r"^(www|careers|jobs|apply|boards|boards-api|job-boards|about|global|corporate)\.", "", host)
            root = host.split(".")[0]
            if (
                root
                and len(root) >= 2
                and root not in slugs
                and root
                not in (
                    "myworkdayjobs",
                    "oraclecloud",
                    "greenhouse",
                    "lever",
                    "ashbyhq",
                    "smartrecruiters",
                    "workable",
                    "ycombinator",
                )
            ):
                slugs.insert(0, root)
        except Exception:
            pass
    return slugs[:3]


async def probe_company(
    client: httpx.AsyncClient, sem: asyncio.Semaphore, row: dict
) -> tuple[str, str, list[dict]] | None:
    name = row["name"]
    url = row["career_url"] or ""
    if url and not career_host(url):
        return None
    slugs = generate_slugs(name, url)

    async with sem:
        # 1. Fast probe Greenhouse, Ashby, Lever, SmartRecruiters, Workable by slug
        for slug in slugs:
            # Greenhouse
            try:
                r = await pinned_request(client, "GET",
                    f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false", timeout=5.0
                )
                if r.status_code == 200 and '"jobs"' in r.text[:200]:
                    return (
                        name,
                        "greenhouse",
                        [
                            {
                                "type": "greenhouse",
                                "slug": slug,
                                "region": "Global",
                                "url": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false",
                            }
                        ],
                    )
            except (httpx.HTTPError, scout_ai.PlannerError, ValueError) as exc:
                logger.debug("Greenhouse probe failed (%s)", type(exc).__name__)
            # Ashby
            try:
                r = await pinned_request(client, "GET", f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=5.0)
                if r.status_code == 200 and '"jobs"' in r.text[:200]:
                    return (
                        name,
                        "ashby",
                        [
                            {
                                "type": "ashby",
                                "slug": slug,
                                "region": "Global",
                                "url": f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                            }
                        ],
                    )
            except (httpx.HTTPError, scout_ai.PlannerError, ValueError) as exc:
                logger.debug("Ashby probe failed (%s)", type(exc).__name__)
            # Lever
            try:
                r = await pinned_request(client, "GET", f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=5.0)
                if r.status_code == 200 and r.text.strip().startswith("[") and len(r.text) > 5:
                    return (
                        name,
                        "lever",
                        [
                            {
                                "type": "lever",
                                "slug": slug,
                                "region": "Global",
                                "url": f"https://api.lever.co/v0/postings/{slug}?mode=json",
                            }
                        ],
                    )
            except (httpx.HTTPError, scout_ai.PlannerError, ValueError) as exc:
                logger.debug("Lever probe failed (%s)", type(exc).__name__)
            # SmartRecruiters
            try:
                r = await pinned_request(client, "GET",
                    f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1", timeout=5.0
                )
                if r.status_code == 200 and '"totalFound"' in r.text[:200]:
                    d = r.json()
                    if isinstance(d, dict) and isinstance(d.get("totalFound"), int) and d["totalFound"] > 0:
                        return (
                            name,
                            "smartrecruiters",
                            [
                                {
                                    "type": "smartrecruiters",
                                    "slug": slug,
                                    "region": "Global",
                                    "url": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100",
                                }
                            ],
                        )
            except (httpx.HTTPError, scout_ai.PlannerError, ValueError) as exc:
                logger.debug("SmartRecruiters probe failed (%s)", type(exc).__name__)

        # 2. If direct career page URL exists, fetch HTML & detect embedded ATS links
        if url and "google.com/search" not in url and "linkedin.com" not in url:
            try:
                r = await pinned_request(client, "GET", url, timeout=6.0)
                if r.status_code == 200:
                    ats_t, cfg = detect_ats_from_url(url)
                    if ats_t != "portal_only" and cfg:
                        cfg["region"] = "Global"
                        return (name, ats_t, [cfg])
                    html = r.text[:120000]
                    for pat, atype, fmt in [
                        (
                            r"(?:boards|job-boards)\.greenhouse\.io/([a-zA-Z0-9_-]+)",
                            "greenhouse",
                            "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=false",
                        ),
                        (
                            r"jobs\.ashbyhq\.com/([a-zA-Z0-9._-]+)",
                            "ashby",
                            "https://api.ashbyhq.com/posting-api/job-board/{}",
                        ),
                        (
                            r"jobs\.lever\.co/([a-zA-Z0-9._-]+)",
                            "lever",
                            "https://api.lever.co/v0/postings/{}?mode=json",
                        ),
                        (
                            r"jobs\.smartrecruiters\.com/([a-zA-Z0-9._-]+)",
                            "smartrecruiters",
                            "https://api.smartrecruiters.com/v1/companies/{}/postings?limit=100",
                        ),
                        (
                            r"apply\.workable\.com/([a-zA-Z0-9._-]+)",
                            "workable",
                            "https://apply.workable.com/api/v3/accounts/{}/jobs",
                        ),
                    ]:
                        m = re.search(pat, html, re.I)
                        if m:
                            slug = m.group(1)
                            if slug.lower() not in ("embed", "jobs", "api", "v1", "careers"):
                                return (
                                    name,
                                    atype,
                                    [{"type": atype, "slug": slug, "region": "Global", "url": fmt.format(slug)}],
                                )
            except (httpx.HTTPError, scout_ai.PlannerError, ValueError) as exc:
                logger.warning("Career page probe failed (%s)", type(exc).__name__)
    return None


async def run_ats_discovery(tiers: list[str] | None = None, concurrency: int = 45) -> dict:
    """Auto-fingerprint ATS APIs for all portal_only companies in SQLite."""
    t0 = time.time()
    conn = get_conn()
    cur = conn.cursor()
    q = "SELECT name, tier, career_url FROM companies WHERE ats_type = 'portal_only'"
    rows = [dict(r) for r in cur.execute(q).fetchall()]
    if tiers:
        rows = [r for r in rows if any(r["tier"].startswith(t) for t in tiers)]

    print(f"[Discovery] Probing {len(rows)} companies across Greenhouse / Ashby / Lever / SmartRecruiters / HTML...")
    sem = asyncio.Semaphore(concurrency)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
    }
    found = 0
    by_type: dict[str, int] = {}

    async with httpx.AsyncClient(
        headers=headers, http2=False, trust_env=False, follow_redirects=False, limits=httpx.Limits(max_connections=80, max_keepalive_connections=0)
    ) as client:
        tasks = [probe_company(client, sem, r) for r in rows]
        results = await asyncio.gather(*tasks)

    now = utc_now()
    for res in results:
        if not res:
            continue
        cname, ats_type, cfgs = res
        cur.execute(
            """
            UPDATE companies
            SET ats_type = ?, ats_configs_json = ?, regions = CASE WHEN regions = '' THEN 'Global' ELSE regions END, updated_at = ?
            WHERE name = ?
        """,
            (ats_type, json.dumps(cfgs), now, cname),
        )
        found += 1
        by_type[ats_type] = by_type.get(ats_type, 0) + 1

    conn.commit()
    total_api = cur.execute("SELECT COUNT(*) FROM companies WHERE ats_type != 'portal_only'").fetchone()[0]
    conn.close()
    dt = round(time.time() - t0, 1)
    return {
        "probed": len(rows),
        "newly_discovered": found,
        "by_type": by_type,
        "total_api_companies": total_api,
        "seconds": dt,
    }
