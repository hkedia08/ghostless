"""Ghostless MCP stdio server (JSON-RPC 2.0, zero mandatory external dependencies).

Exposes 4 tools to Claude Desktop, Cursor, and MCP-compatible agents:
- search_fresh_jobs
- get_ghost_index
- check_company_jobs
- list_supported_ats
"""

from __future__ import annotations

import json
import sys
from typing import Any

from .db import get_conn, init_db, visible_jobs_sql
from .ghost_xray import ALLOWED_ATS_HOSTS, GHOST_AGE_THRESHOLD_DAYS, HIDDEN_REPOST_GAP_DAYS
from .live_index import initialize_public_index, load_public_catalog, query_ghost_index

SERVER_INFO = {
    "name": "ghostless-mcp",
    "version": "3.0.0",
}

PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "search_fresh_jobs",
        "description": "Search direct-ATS jobs in Ghostless with Ghost X-Ray freshness filtering, location filters, and company filtering.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword query matching role title, company, location, or domain.",
                },
                "location": {
                    "type": "string",
                    "enum": ["all", "india", "us", "europe", "remote"],
                    "description": "Region filter (default: all).",
                },
                "company": {"type": "string", "description": "Exact or partial company name filter."},
                "freshness": {
                    "type": "string",
                    "enum": ["hide_ghosts", "fresh_72h", "active", "all"],
                    "description": "Freshness filter (default: hide_ghosts).",
                },
                "min_score": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 100,
                    "description": "Minimum fit score (0-100).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Max results to return (default: 20).",
                },
            },
        },
    },
    {
        "name": "get_ghost_index",
        "description": "Get the Ghost Index leaderboard ranking companies by open roles, % fresh (<7d), % ghost (>45d or hidden reposts), and median open age.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional company or domain filter."},
                "sort": {
                    "type": "string",
                    "enum": ["ghost_pct", "fresh_pct", "total_open", "median_days_open", "cleanest"],
                    "description": "Ranking order (default: ghost_pct).",
                },
                "min_jobs": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Minimum open roles per company (default: 1).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Max companies to return (default: 25).",
                },
            },
        },
    },
    {
        "name": "check_company_jobs",
        "description": "Inspect all open direct-ATS roles and Ghost X-Ray health metrics for a specific company.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "company_name": {
                    "type": "string",
                    "description": "Company name to inspect (e.g. 'Stripe', 'OpenAI', 'Razorpay').",
                },
                "include_ghosts": {
                    "type": "boolean",
                    "description": "Include >45d / reposted ghost roles (default: true).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Max jobs to return (default: 30).",
                },
            },
            "required": ["company_name"],
        },
    },
    {
        "name": "list_supported_ats",
        "description": "List supported direct ATS JSON platforms, SSRF allowlisted API hosts, and verified public board counts.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def _ensure_index_ready() -> None:
    init_db()
    conn = get_conn()
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    finally:
        conn.close()
    if cnt == 0:
        initialize_public_index()


def tool_search_fresh_jobs(args: dict[str, Any]) -> dict[str, Any]:
    _ensure_index_ready()
    q = str(args.get("query") or "").strip()
    loc = str(args.get("location") or "all").strip().lower()
    company = str(args.get("company") or "").strip()
    freshness = str(args.get("freshness") or "hide_ghosts").strip().lower()
    min_score = max(0, min(100, int(args.get("min_score") or 0)))
    limit = max(1, min(100, int(args.get("limit") or 20)))

    where = ["j.status = 'NEW'", visible_jobs_sql("j")]
    params: list[Any] = []

    if freshness in ("hide_ghosts", "no_ghost"):
        where.append("j.freshness_tier != 'GHOST'")
    elif freshness in ("fresh_72h", "fresh", "3d"):
        where.append("j.freshness_tier = 'FRESH'")
    elif freshness == "active":
        where.append("j.freshness_tier IN ('FRESH', 'ACTIVE')")

    if min_score > 0:
        where.append("j.fit_score >= ?")
        params.append(min_score)
    if company:
        where.append("LOWER(j.company_name) LIKE ?")
        params.append(f"%{company.lower()}%")
    if q:
        like = f"%{q.lower()}%"
        where.append(
            "(LOWER(j.company_name) LIKE ? OR LOWER(j.title) LIKE ? OR LOWER(j.location) LIKE ? OR LOWER(c.domain) LIKE ?)"
        )
        params.extend([like, like, like, like])
    if loc == "india":
        where.append(
            "(j.region = 'India' OR LOWER(j.location) LIKE '%india%' OR LOWER(j.location) LIKE '%bengaluru%' OR LOWER(j.location) LIKE '%bangalore%' OR LOWER(j.location) LIKE '%hyderabad%' OR LOWER(j.location) LIKE '%mumbai%' OR LOWER(j.location) LIKE '%pune%')"
        )
    elif loc == "us":
        where.append(
            "(j.region = 'US' OR LOWER(j.location) LIKE '%united states%' OR LOWER(j.location) LIKE '%san francisco%' OR LOWER(j.location) LIKE '%new york%' OR LOWER(j.location) LIKE '%seattle%' OR LOWER(j.location) LIKE '%austin%')"
        )
    elif loc == "europe":
        where.append(
            "(j.region = 'Europe' OR LOWER(j.location) LIKE '%london%' OR LOWER(j.location) LIKE '%berlin%' OR LOWER(j.location) LIKE '%amsterdam%' OR LOWER(j.location) LIKE '%dublin%' OR LOWER(j.location) LIKE '%paris%' OR LOWER(j.location) LIKE '%zurich%')"
        )
    elif loc == "remote":
        where.append(
            "(j.region = 'Remote' OR LOWER(j.work_mode) = 'remote' OR LOWER(j.location) LIKE '%remote%' OR LOWER(j.location) LIKE '%anywhere%')"
        )

    where_sql = " AND ".join(where)
    conn = get_conn()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) FROM jobs j JOIN companies c ON c.name = j.company_name WHERE {where_sql}",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT j.job_hash, j.company_name, j.title, j.location, j.region, j.work_mode,
                   j.ats_type, j.url, j.days_open, j.freshness_tier, j.repost_count,
                   j.ghost_reason, j.first_published_at, j.updated_at, j.last_seen_at, j.fit_score, j.salary_text,
                   c.health_ok AS source_health_ok, c.last_checked_at AS source_last_checked_at
            FROM jobs j
            JOIN companies c ON c.name = j.company_name
            WHERE {where_sql}
            ORDER BY j.days_open ASC, j.fit_score DESC
            LIMIT ?
            """,
            params + [limit],
        ).fetchall()
    finally:
        conn.close()

    return {
        "total_matches": total,
        "returned": len(rows),
        "filters": {"query": q, "location": loc, "company": company, "freshness": freshness, "min_score": min_score},
        "jobs": [dict(r) for r in rows],
    }


def tool_get_ghost_index(args: dict[str, Any]) -> dict[str, Any]:
    _ensure_index_ready()
    return query_ghost_index(
        q=str(args.get("query") or ""),
        sort=str(args.get("sort") or "ghost_pct"),
        min_jobs=int(args.get("min_jobs") or 1),
        limit=int(args.get("limit") or 25),
    )


def tool_check_company_jobs(args: dict[str, Any]) -> dict[str, Any]:
    _ensure_index_ready()
    company_name = str(args.get("company_name") or "").strip()
    if not company_name:
        raise ValueError("company_name is required")
    include_ghosts = bool(args.get("include_ghosts", True))
    limit = max(1, min(100, int(args.get("limit") or 30)))

    conn = get_conn()
    try:
        comp = conn.execute(
            "SELECT name, tier, domain, comp_band, market, ats_type, career_url, health_ok, last_checked_at FROM companies WHERE LOWER(name) = ? OR LOWER(name) LIKE ? ORDER BY (LOWER(name) = ?) DESC LIMIT 1",
            (company_name.lower(), f"%{company_name.lower()}%", company_name.lower()),
        ).fetchone()
        target_name = comp["name"] if comp else company_name
        where = ["status = 'NEW'", "LOWER(company_name) = ?", visible_jobs_sql()]
        params: list[Any] = [target_name.lower()]
        if not include_ghosts:
            where.append("freshness_tier != 'GHOST'")
        rows = conn.execute(
            f"""
            SELECT job_hash, title, location, region, work_mode, ats_type, url,
                   days_open, freshness_tier, repost_count, ghost_reason,
                   first_published_at, updated_at, last_seen_at, fit_score, salary_text, department
            FROM jobs
            WHERE {" AND ".join(where)}
            ORDER BY days_open ASC, fit_score DESC
            LIMIT ?
            """,
            params + [limit],
        ).fetchall()
    finally:
        conn.close()

    ghost_summary = query_ghost_index(q=target_name, min_jobs=1, limit=5)
    matched_summary = next(
        (item for item in ghost_summary["items"] if item["company_name"].lower() == target_name.lower()),
        None,
    )
    return {
        "company": dict(comp) if comp else {"name": target_name},
        "ghost_index": matched_summary,
        "total_returned": len(rows),
        "jobs": [dict(r) for r in rows],
    }


def tool_list_supported_ats(_args: dict[str, Any]) -> dict[str, Any]:
    catalog = load_public_catalog()
    by_ats: dict[str, int] = {}
    for b in catalog:
        k = str(b.get("ats_type") or "unknown").lower()
        by_ats[k] = by_ats.get(k, 0) + 1
    return {
        "supported_public_index_ats": [
            {
                "ats": "greenhouse",
                "api_host": "boards-api.greenhouse.io",
                "verified_boards": by_ats.get("greenhouse", 0),
            },
            {"ats": "ashby", "api_host": "api.ashbyhq.com", "verified_boards": by_ats.get("ashby", 0)},
            {"ats": "lever", "api_host": "api.lever.co", "verified_boards": by_ats.get("lever", 0)},
            {
                "ats": "smartrecruiters",
                "api_host": "api.smartrecruiters.com",
                "verified_boards": by_ats.get("smartrecruiters", 0),
            },
        ],
        "local_scanner_additional_ats": ["workday", "workable", "oracle_hcm"],
        "allowed_ats_hosts": sorted(ALLOWED_ATS_HOSTS),
        "total_verified_public_boards": len(catalog),
        "ghost_xray_rules": {
            "fresh_max_days": 3,
            "active_max_days": 21,
            "aging_max_days": GHOST_AGE_THRESHOLD_DAYS,
            "ghost_min_days": GHOST_AGE_THRESHOLD_DAYS + 1,
            "hidden_repost_gap_days": HIDDEN_REPOST_GAP_DAYS,
        },
    }


_TOOL_DISPATCH = {
    "search_fresh_jobs": tool_search_fresh_jobs,
    "get_ghost_index": tool_get_ghost_index,
    "check_company_jobs": tool_check_company_jobs,
    "list_supported_ats": tool_list_supported_ats,
}


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request and return the response dict (or None for notifications)."""
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "notifications/initialized" or (req_id is None and str(method or "").startswith("notifications/")):
        return None

    def _ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return _ok(
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            }
        )

    if method == "ping":
        return _ok({})

    if method == "tools/list":
        return _ok({"tools": TOOLS_SPEC})

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        fn = _TOOL_DISPATCH.get(name)
        if fn is None:
            return _err(-32602, f"Unknown tool: {name}")
        try:
            payload = fn(arguments)
            return _ok(
                {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
                    "isError": False,
                }
            )
        except Exception as exc:
            return _ok(
                {
                    "content": [{"type": "text", "text": f"Error executing {name}: {exc}"}],
                    "isError": True,
                }
            )

    return _err(-32601, f"Method not found: {method}")


def main() -> None:
    """Run the Ghostless MCP JSON-RPC 2.0 stdio loop."""
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_jsonrpc_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
