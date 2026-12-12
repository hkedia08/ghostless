import html
from datetime import datetime
from pathlib import Path
from .db import get_conn, get_stats, REPORTS_DIR


def generate_dashboard() -> Path:
    conn = get_conn()
    stats = get_stats()

    hot_jobs = [
        dict(r)
        for r in conn.execute("""
        SELECT j.*, c.conns, c.recs, c.top_contacts, c.first_li_url, c.tracker_status, c.comp_band
        FROM jobs j
        JOIN companies c ON c.name = j.company_name
        WHERE j.fit_score >= 65 AND j.status = 'NEW'
        ORDER BY j.is_new_this_run DESC, j.fit_score DESC, c.recs DESC, c.conns DESC
        LIMIT 300
    """).fetchall()
    ]

    referral_jobs = [
        dict(r)
        for r in conn.execute("""
        SELECT j.*, c.conns, c.recs, c.top_contacts, c.first_li_url, c.tracker_status, c.comp_band
        FROM jobs j
        JOIN companies c ON c.name = j.company_name
        WHERE j.apply_lane = 'REFERRAL_FIRST' AND j.status = 'NEW'
        ORDER BY j.fit_score DESC, c.recs DESC, c.conns DESC
        LIMIT 150
    """).fetchall()
    ]

    auto_jobs = [
        dict(r)
        for r in conn.execute("""
        SELECT j.*, c.conns, c.recs, c.top_contacts, c.first_li_url, c.tracker_status, c.comp_band
        FROM jobs j
        JOIN companies c ON c.name = j.company_name
        WHERE j.apply_lane = 'AUTO_FORM' AND j.status = 'NEW' AND j.fit_score >= 65
        ORDER BY j.fit_score DESC, j.first_seen_at DESC
        LIMIT 150
    """).fetchall()
    ]

    last_run = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()

    def render_rows(rows: list[dict]) -> str:
        out = []
        for r in rows:
            badge_new = '<span class="pill new">NEW</span>' if r.get("is_new_this_run") else ""
            tier_short = r["tier"].split(" - ")[0]
            lane_cls = (
                "lane-ref"
                if r["apply_lane"] == "REFERRAL_FIRST"
                else ("lane-auto" if r["apply_lane"] == "AUTO_FORM" else "lane-portal")
            )
            ref_html = ""
            if r.get("conns", 0) > 0:
                li = r.get("first_li_url") or ""
                contacts = html.escape(str(r.get("top_contacts") or "")[:45])
                if li.startswith("http"):
                    ref_html = f'<a href="{html.escape(li)}" target="_blank" class="ref-link">{r["conns"]} conns ({r["recs"]} rec) — {contacts}</a>'
                else:
                    ref_html = f"{r['conns']} conns ({r['recs']} rec)"
            else:
                ref_html = '<span class="muted">—</span>'

            out.append(f"""
            <tr data-tier="{html.escape(tier_short)}" data-lane="{html.escape(r["apply_lane"])}" data-text="{html.escape((r["company_name"] + " " + r["title"] + " " + r["location"]).lower())}">
              <td><span class="score s-{r["fit_label"].lower()}">{r["fit_score"]}</span> {badge_new}</td>
              <td><strong>{html.escape(r["company_name"])}</strong><br><span class="muted">{html.escape(tier_short)} · {html.escape(r.get("comp_band") or "")}</span></td>
              <td><a href="{html.escape(r["url"])}" target="_blank" class="job-link">{html.escape(r["title"])}</a><br><span class="muted">{html.escape(r["location"] or "Global")} · {html.escape(r["ats_type"] or "")}</span></td>
              <td><span class="pill {lane_cls}">{html.escape(r["apply_lane"])}</span></td>
              <td>{ref_html}</td>
              <td><span class="muted">{html.escape(r.get("tracker_status") or "Not Applied")}</span></td>
            </tr>""")
        return "\n".join(out)

    ats_pills = " ".join(f'<span class="ats-chip">{k}: <b>{v}</b></span>' for k, v in stats["ats_breakdown"].items())
    run_info = (
        f"Last scan: {last_run['finished_at']} ({last_run['duration_sec']}s · {last_run['feeds_ok']}/{last_run['feeds_ok'] + last_run['feeds_err']} feeds OK)"
        if last_run
        else "Not scanned yet"
    )

    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>JobOS — Multi-Company ATS Command Center</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  h1 {{ margin:0 0 6px 0; font-size:24px; color:#f8fafc; }}
  .sub {{ color:#94a3b8; font-size:13px; margin-bottom:18px; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(160px, 1fr)); gap:12px; margin-bottom:18px; }}
  .kpi {{ background:#111827; border:1px solid #1e293b; border-radius:10px; padding:14px; }}
  .kpi .val {{ font-size:26px; font-weight:700; color:#38bdf8; }}
  .kpi .lbl {{ font-size:12px; color:#94a3b8; margin-top:4px; }}
  .ats-bar {{ margin-bottom:18px; display:flex; flex-wrap:wrap; gap:8px; }}
  .ats-chip {{ background:#1e293b; padding:4px 10px; border-radius:999px; font-size:12px; color:#cbd5e1; }}
  .controls {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:14px; align-items:center; }}
  input.search {{ background:#111827; border:1px solid #334155; color:#f8fafc; padding:8px 12px; border-radius:8px; width:320px; font-size:13px; }}
  .tab-btn {{ background:#1e293b; color:#cbd5e1; border:none; padding:8px 14px; border-radius:8px; cursor:pointer; font-weight:600; font-size:13px; }}
  .tab-btn.active {{ background:#2563eb; color:#fff; }}
  table {{ width:100%; border-collapse:collapse; background:#111827; border-radius:10px; overflow:hidden; font-size:13px; }}
  th {{ text-align:left; padding:10px 12px; background:#1e293b; color:#94a3b8; font-size:11px; text-transform:uppercase; }}
  td {{ padding:10px 12px; border-top:1px solid #1e293b; vertical-align:top; }}
  tr:hover {{ background:#172033; }}
  .job-link {{ color:#60a5fa; text-decoration:none; font-weight:600; }}
  .job-link:hover {{ text-decoration:underline; }}
  .ref-link {{ color:#fbbf24; text-decoration:none; font-size:12px; }}
  .muted {{ color:#94a3b8; font-size:11px; }}
  .score {{ display:inline-block; padding:2px 7px; border-radius:6px; font-weight:700; font-size:12px; }}
  .s-hot {{ background:#166534; color:#bbf7d0; }}
  .s-good {{ background:#1e40af; color:#bfdbfe; }}
  .s-check {{ background:#334155; color:#cbd5e1; }}
  .pill {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
  .pill.new {{ background:#dc2626; color:#fff; margin-left:4px; }}
  .lane-ref {{ background:#78350f; color:#fde68a; }}
  .lane-auto {{ background:#065f46; color:#a7f3d0; }}
  .lane-portal {{ background:#334155; color:#cbd5e1; }}
  .hidden {{ display:none; }}
</style>
</head>
<body>
  <h1>JobOS — Worldwide Company ATS Command Center</h1>
  <div class="sub">{html.escape(run_info)} · Generated {datetime.now().strftime("%Y-%m-%d %H:%M IST")}</div>

  <div class="kpis">
    <div class="kpi"><div class="val">{stats["total_companies"]}</div><div class="lbl">Pure Target Companies</div></div>
    <div class="kpi"><div class="val">{stats["api_companies"]}</div><div class="lbl">Live Auto-API Companies</div></div>
    <div class="kpi"><div class="val">{stats["total_jobs"]}</div><div class="lbl">Matched SDE-2/Sr Jobs</div></div>
    <div class="kpi"><div class="val">{stats["new_jobs"]}</div><div class="lbl">Brand-New This Run</div></div>
    <div class="kpi"><div class="val">{stats["hot_jobs"]}</div><div class="lbl">HOT Queue (Score ≥70)</div></div>
    <div class="kpi"><div class="val">{len(auto_jobs)}</div><div class="lbl">Auto-Apply Ready (Lane A)</div></div>
  </div>

  <div class="ats-bar">{ats_pills}</div>

  <div class="controls">
    <button class="tab-btn active" onclick="showTab('hot', this)">HOT Queue ({len(hot_jobs)})</button>
    <button class="tab-btn" onclick="showTab('ref', this)">Referral-First T1 ({len(referral_jobs)})</button>
    <button class="tab-btn" onclick="showTab('auto', this)">Auto-Apply Ready ({len(auto_jobs)})</button>
    <input class="search" id="q" placeholder="Filter company, role, location (e.g. bengaluru, remote, ai)..." oninput="filterRows()">
  </div>

  <div id="tab-hot">
    <table><thead><tr><th>Score</th><th>Company</th><th>Role & Location</th><th>Lane</th><th>1st-Deg Referrals</th><th>Tracker</th></tr></thead>
    <tbody>{render_rows(hot_jobs)}</tbody></table>
  </div>
  <div id="tab-ref" class="hidden">
    <table><thead><tr><th>Score</th><th>Company</th><th>Role & Location</th><th>Lane</th><th>1st-Deg Referrals</th><th>Tracker</th></tr></thead>
    <tbody>{render_rows(referral_jobs)}</tbody></table>
  </div>
  <div id="tab-auto" class="hidden">
    <table><thead><tr><th>Score</th><th>Company</th><th>Role & Location</th><th>Lane</th><th>1st-Deg Referrals</th><th>Tracker</th></tr></thead>
    <tbody>{render_rows(auto_jobs)}</tbody></table>
  </div>

<script>
function showTab(id, btn) {{
  ['hot','ref','auto'].forEach(t => document.getElementById('tab-'+t).classList.toggle('hidden', t !== id));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  filterRows();
}}
function filterRows() {{
  const q = document.getElementById('q').value.toLowerCase().trim();
  document.querySelectorAll('tbody tr').forEach(tr => {{
    tr.style.display = !q || tr.dataset.text.includes(q) ? '' : 'none';
  }});
}}
</script>
</body>
</html>"""

    out_path = REPORTS_DIR / "jobos_dashboard.html"
    out_path.write_text(page, encoding="utf-8")
    return out_path
