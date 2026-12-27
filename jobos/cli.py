import argparse
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from .db import init_db, get_stats
from .bootstrap import sync_master_and_existing_feeds, run_ats_discovery
from .scanner import run_full_scan
from .applier import run_auto_apply
from .dashboard import generate_dashboard
from .doctor import init_profile, run_doctor, scan_workbook_error


def _accounts_report(days: int, feedback: int) -> None:
    from .saas.config import _valid_database_url

    url = os.environ.get("SAAS_DATABASE_URL", "").strip()
    if not _valid_database_url(url):
        print("ERROR: set SAAS_DATABASE_URL to the Ghostless account database. Remote PostgreSQL requires "
              "sslmode=require or stronger.", file=sys.stderr)
        raise SystemExit(1)
    try:
        from .saas import data
        from .saas.storage import Database

        with closing(Database(url)) as db:
            report = data.metrics_report(db, days)
            report["recent_feedback"] = data.list_feedback(db, feedback) if feedback else []
    except ImportError as exc:
        print("ERROR: account dependencies are missing (pip install 'ghostless[saas]').", file=sys.stderr)
        raise SystemExit(1) from exc
    except sqlite3.DatabaseError as exc:
        print("ERROR: cannot read the account database. Check the path and run migrations at server startup.",
              file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(report, indent=2, default=str))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        prog="jobos", description="JobOS — Unified Company ATS Discovery, Scanner & Safe Auto-Apply Engine"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_disc = sub.add_parser(
        "discover", help="Sync Master Excel + 337 feeds and auto-fingerprint ATS APIs for all 1,310 companies"
    )
    p_disc.add_argument("--tiers", nargs="*", default=None, help="Optional tier prefixes e.g. 'Tier 1' 'Tier 2'")
    p_disc.add_argument("--concurrency", type=int, default=45)

    p_scan = sub.add_parser("scan", help="Scan all live API companies, score jobs, and build dashboard")
    p_scan.add_argument("--concurrency", type=int, default=50)

    p_app = sub.add_parser("apply", help="Run Playwright Auto-Apply agent on top AUTO_FORM jobs")
    p_app.add_argument("--live", action="store_true", help="Actually submit applications (default is dry-run)")
    p_app.add_argument("--limit", type=int, default=5, help="Max jobs to process")
    p_app.add_argument("--min-score", type=int, default=70)

    p_run = sub.add_parser("run", help="Single non-stop pipeline: Sync -> Scan -> Dashboard (optional --apply)")
    p_run.add_argument("--discover", action="store_true", help="Also run ATS auto-fingerprinter")
    p_run.add_argument("--apply-live", action="store_true", help="Also live-submit top AUTO_FORM jobs")
    p_run.add_argument("--apply-limit", type=int, default=5)

    p_daemon = sub.add_parser("daemon", help="Non-stop 24/7 loop running scan + dashboard every N hours")
    p_daemon.add_argument("--interval-hours", type=float, default=6.0)
    p_daemon.add_argument("--apply-live", action="store_true")
    p_daemon.add_argument("--apply-limit", type=int, default=5)

    p_serve = sub.add_parser("serve", help="Start the JobOS FastAPI Web App + UI")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    p_init = sub.add_parser("init", help="Create a local gitignored jobos/profile.json from profile.example.json")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing profile.json")

    p_doc = sub.add_parser("doctor", help="Check Python, SQLite, profile, personal scan workbook, feeds and Playwright")
    p_doc.add_argument("--json", action="store_true", help="Output diagnostics as JSON")

    p_demo = sub.add_parser("demo", help="Launch instant offline synthetic demo (zero personal data)")
    p_demo.add_argument("--host", default="127.0.0.1")
    p_demo.add_argument("--port", type=int, default=8765)

    p_live = sub.add_parser("live", help="Launch Live Public Index mode (200+ verified ATS boards, zero PII)")
    p_live.add_argument("--host", default="127.0.0.1")
    p_live.add_argument("--port", type=int, default=8765)

    sub.add_parser("mcp", help="Run Ghostless MCP stdio server (for Claude Desktop / Cursor)")
    sub.add_parser("status", help="Show SQLite JobOS stats")
    p_acct = sub.add_parser(
        "accounts-report", help="Show opt-in aggregate account metrics and recent feedback (needs SAAS_DATABASE_URL)"
    )
    p_acct.add_argument("--days", type=int, default=28, help="Metrics window in days (1-365)")
    p_acct.add_argument("--feedback", type=int, default=20, help="Number of recent feedback messages to show")
    metrics = sub.add_parser("metrics-report", help="Read aggregate product metrics from local or configured storage")
    metrics.add_argument("--days", type=int, default=14)
    metrics.add_argument("--json", action="store_true")
    requests = sub.add_parser("requests-report", help="Review candidate boards without promoting them")
    requests.add_argument("--top", type=int, default=25)
    requests.add_argument("--export-catalog-json", action="store_true")
    p_release = sub.add_parser(
        "release-check", help="Read-only check that a host serves this installed package's UI build and can serve guests "
        "(exit 0 match, 1 stale, 2 invalid evidence, 3 right build but unavailable)"
    )
    p_release.add_argument("url", help="Base URL, e.g. https://getghostless.vercel.app")
    p_release.add_argument("--json", action="store_true")

    args = parser.parse_args()

    if args.cmd == "release-check":
        from .release_check import EXIT_CODES, check_release, format_report

        try:
            report = check_release(args.url)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        print(json.dumps(report, indent=2) if args.json else format_report(report))
        if report["verdict"] != "match":
            raise SystemExit(EXIT_CODES[report["verdict"]])
        return

    # Standalone reports must resolve the same adjacent history file as `ghostless live`.
    if args.cmd in {"live", "metrics-report", "requests-report"} and not os.environ.get("JOBOS_DB_PATH", "").strip():
        os.environ["JOBOS_DB_PATH"] = os.path.join(tempfile.gettempdir(), "ghostless_live.db")

    if args.cmd in {"metrics-report", "requests-report"}:
        from . import analytics, company_requests, history
        from .saas.storage import Database

        try:
            with closing(Database(history.history_url(cli=True), history_only=True)) as db:
                if args.cmd == "metrics-report":
                    report = analytics.query_admin_metrics(db, args.days)
                    if not args.json:
                        coverage = report["coverage"]
                        print(f"UTC {coverage['start_day']} to {coverage['end_day']}: "
                              f"{coverage['days_with_rollups']}/{report['window_days']} days with persisted rollups.")
                        for key in ("window", "coverage", "unique_visitors_sum", "journeys"):
                            print(report["scope"][key])
                        for key, value in report["summary"].items():
                            print(f"{key}: {value if value is not None else 'not available'}")
                        return
                else:
                    report = company_requests.ranked_requests(db, args.top, export=args.export_catalog_json)
                print(json.dumps(report, indent=2, default=str))
        except (*history.database_errors(), ImportError, ValueError) as exc:
            print("ERROR: cannot read history storage. Check the configured URL, driver and server migrations.", file=sys.stderr)
            raise SystemExit(1) from exc
        return

    if args.cmd == "init":
        try:
            written = init_profile(force=args.force)
            print(f"Created {written} (gitignored). For personal scans, edit your profile and configure "
                  "the master workbook (state/master_companies.xlsx or JOBOS_MASTER_XLSX), then run `jobos doctor`.")
        except FileExistsError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        return

    if args.cmd == "doctor":
        report = run_doctor()
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print("JobOS Diagnostics")
            print("=" * 64)
            for item in report["checks"]:
                print(f"[{item['status']:4s}] {item['name']:11s} - {item['detail']}")
            print("-" * 64)
            if report["ok"]:
                print("Status: READY" if report["scan_ready"] else "Status: GUEST ONLY")
            else:
                print("Status: ACTION REQUIRED")
        if not report["ok"]:
            raise SystemExit(1)
        return

    if args.cmd == "demo":
        import uvicorn

        demo_db = os.path.join(tempfile.gettempdir(), "jobos_synthetic_demo.db")
        if os.path.exists(demo_db):
            os.remove(demo_db)
        os.environ["JOBOS_DB_PATH"] = demo_db
        os.environ["JOBOS_DEMO"] = "1"
        os.environ["JOBOS_DISABLE_SCHEDULER"] = "1"
        print(f"[Ghostless Synthetic Demo] http://{args.host}:{args.port} (isolated temp DB, zero personal data)")
        uvicorn.run("jobos.server:app", host=args.host, port=args.port, log_level="warning", proxy_headers=False)
        return

    if args.cmd == "live":
        import uvicorn

        os.environ["JOBOS_LIVE_INDEX"] = "1"
        print(f"[Ghostless Live Public Index] http://{args.host}:{args.port} (200+ verified ATS boards, zero PII)")
        uvicorn.run("jobos.server:app", host=args.host, port=args.port, log_level="warning", proxy_headers=False)
        return

    if args.cmd == "accounts-report":
        _accounts_report(max(1, min(args.days, 365)), max(0, min(args.feedback, 500)))
        return

    if args.cmd == "mcp":
        from .mcp_server import main as mcp_main

        mcp_main()
        return

    if args.cmd in {"discover", "scan", "run", "daemon"} and (error := scan_workbook_error()):
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)

    init_db()

    if args.cmd == "status":
        print(json.dumps(get_stats(), indent=2))
        return

    if args.cmd == "serve":
        import uvicorn

        print(f"[JobOS Web App] http://{args.host}:{args.port}")
        uvicorn.run("jobos.server:app", host=args.host, port=args.port, log_level="warning", proxy_headers=False)
        return

    if args.cmd == "discover":
        sync_res = sync_master_and_existing_feeds()
        print("[Sync]", json.dumps(sync_res))
        disc_res = asyncio.run(run_ats_discovery(tiers=args.tiers, concurrency=args.concurrency))
        print("[Discovery]", json.dumps(disc_res))
        return

    if args.cmd == "scan":
        sync_master_and_existing_feeds()
        res = asyncio.run(run_full_scan(max_concurrency=args.concurrency))
        print("[Scan]", json.dumps(res))
        dash = generate_dashboard()
        print(f"[Dashboard] {dash}")
        return

    if args.cmd == "apply":
        res = asyncio.run(run_auto_apply(limit=args.limit, live=args.live, min_score=args.min_score))
        print("[Apply]", json.dumps(res, indent=2))
        return

    if args.cmd == "run":
        sync_res = sync_master_and_existing_feeds()
        print("[Sync]", json.dumps(sync_res))
        if args.discover:
            disc_res = asyncio.run(run_ats_discovery())
            print("[Discovery]", json.dumps(disc_res))
        scan_res = asyncio.run(run_full_scan())
        print("[Scan]", json.dumps(scan_res))
        if args.apply_live:
            app_res = asyncio.run(run_auto_apply(limit=args.apply_limit, live=True))
            print("[Apply]", json.dumps(app_res))
        dash = generate_dashboard()
        print(f"[Dashboard] {dash}")
        return

    if args.cmd == "daemon":
        print(f"[JobOS Daemon] Starting non-stop loop (every {args.interval_hours}h)...")
        while True:
            try:
                sync_master_and_existing_feeds()
                scan_res = asyncio.run(run_full_scan())
                print("[Daemon Scan]", json.dumps(scan_res))
                if args.apply_live:
                    app_res = asyncio.run(run_auto_apply(limit=args.apply_limit, live=True))
                    print("[Daemon Apply]", json.dumps(app_res))
                dash = generate_dashboard()
                print(f"[Daemon Dashboard] {dash}")
            except Exception as e:
                print(f"[Daemon Error] {e}")
            time.sleep(max(300, int(args.interval_hours * 3600)))


if __name__ == "__main__":
    main()
