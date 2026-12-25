import { ICON, S, esc, safeUrl } from './core.js';
import { getLocalStatus, refreshTrackedListings, rememberOpeningsEntry, searchFilters, updateEmptySearchHint } from './storage.js';
import { companyPath, freshRolesButton, medianLabel, spotlightStrip, statusVersion } from './job-actions.js';
import {
  atsLabel, freshnessBadge, gradeClass, hasAtsDate, indexGrade, isExampleJob, listingLinks, locationLabel, monogram,
  observationHistory, referrerUrl, salaryLabel, sourceCheckNote
} from './feeds-metrics.js';
import { W, renderWorkspace } from './workspace.js';
import { renderScoutResults } from './career-scout.js';
import { pendingEdit, presets, renderDock, renderHero, updateFilterSummary, validSearchLength } from './search-ui.js';
import { computeMatchesForJobs, readiness } from './resume-matcher.js';
import { initInspector } from './inspector.js';

export let renderRequest = 0;
let pendingSearch;

function loadOpenings(params) {
  const url = '/api/jobs?' + params;
  // If the debounce already fired, submitting the same search can use its pending response.
  if (pendingSearch?.url === url) return pendingSearch.promise;
  const promise = fetch(url).then(response => {
    if (!response.ok) throw new Error('Jobs request failed');
    return response.json();
  }).finally(async () => {
    // A queued edit will supersede this render, unless a URL check cancels the edit.
    if (pendingEdit) await pendingEdit;
    if (pendingSearch?.promise === promise) pendingSearch = null;
  });
  pendingSearch = {url, promise};
  return promise;
}

export function saveButton(status) {
  const saved = status === 'SAVED';
  return `<button class="pill-btn ${saved?'matched':''}" data-action="save" data-set-status="${saved?'NEW':'SAVED'}" title="${saved?'Remove from Saved':'Save role'}" aria-pressed="${saved}"
    aria-description="${saved ? 'Remove this role from Tracker' : 'Save this role to Tracker'}">
    ${ICON.bookmark} ${saved?'Saved':'Save'}
  </button>`;
}

export function renderJobCard(j, matchInfo, proof = '') {
  const localSt = S.mode === 'live_index' ? getLocalStatus(j.job_hash) : (j.status || 'NEW');
  const {href, reference, review, fallback} = listingLinks(j);
  const availability = isExampleJob(j) ? 'Illustrative example, not a confirmed opening'
    : sourceCheckNote(j, true) || (!hasAtsDate(j) ? 'Original listing age is unknown' : '');
  const displayScore = matchInfo ? matchInfo.score : 0;
  const sbCls = displayScore >= 75 ? 'sb-hot' : (displayScore >= 55 ? 'sb-good' : (displayScore >= 35 ? 'sb-mid' : 'sb-check'));

  const skillsHtml = matchInfo && (matchInfo.matched.length || matchInfo.missing.length)
    ? `<div class="match-row">
         ${matchInfo.matched.map(s => `<span class="tag t-skill-hit">✓ ${esc(s)}</span>`).join('')}
         ${matchInfo.missing.slice(0,4).map(s => `<span class="tag t-skill-miss">+ ${esc(s)}</span>`).join('')}
       </div>`
    : '';

  return `
  <article class="card job-card${S.view === 'jobs' ? ' gl-row' : ''}" data-job="${esc(j.job_hash)}" data-tracker-version="${esc(statusVersion(S.tracker[j.job_hash]))}">
    <div class="card-top">
        ${monogram(j.company_name)}
        <div class="job-info">
          <div class="company-heading">
            <button class="comp-btn" data-company="${esc(j.company_name)}">${esc(j.company_name)}</button>
            ${j.domain ? `<span class="company-domain" title="${esc(j.domain)}">${esc(j.domain)}</span>` : ''}
            <span class="badge ats-pill">${esc(atsLabel(j.ats_type))}</span>
            ${matchInfo ? `<span class="score-badge ${sbCls}" title="Local keyword similarity, not a hiring probability">${displayScore}%<small>keywords</small></span>` : ''}
          </div>
          <button class="role-btn" data-detail>${esc(j.title)}</button>
          <div class="comp-row">${locationLabel(j)}</div>
          <div class="job-signals">
            ${freshnessBadge(j, true)}
            ${reference ? `<span class="badge">Posting ref: ${esc(reference)}</span>` : ''}
            ${observationHistory(j, true)}
            ${salaryLabel(j)}
          </div>
          ${skillsHtml}
          ${proof}
        </div>
    </div>
      <div class="card-actions">
        ${isExampleJob(j) ? '<span class="saved-search-note">Example only · no application link</span>'
          : !href && !fallback ? '<span>Link unavailable</span>'
          : review ? '<button type="button" class="pill-btn apply-link" data-detail data-review-link>Review link</button>'
          : `<a class="pill-btn primary apply-link" href="${href}" target="_blank" rel="noopener noreferrer" data-event="apply">Direct Apply ${ICON.ext}<span class="sr-only"> at ${esc(j.company_name)} (opens in a new tab)</span></a>`}
        ${saveButton(localSt)}
        <details class="job-more">
          <summary data-action="more" aria-label="More actions for ${esc(j.title)}"><span aria-hidden="true">⋯</span></summary>
          <div class="more-actions">
        <a class="pill-btn" href="${esc(referrerUrl(j.company_name, j.location))}" target="_blank" rel="noopener noreferrer" data-event="referral_click" title="Find engineers &amp; recruiters at ${esc(j.company_name)}">
          ${ICON.users} Referrer
        </a>
        <button class="pill-btn ${localSt==='APPLIED'?'matched':''}" data-set-status="${localSt==='APPLIED'?'NEW':'APPLIED'}" title="Mark Applied">
          ${ICON.check} ${localSt==='APPLIED'?'Applied':'Done'}
        </button>
        <button class="pill-btn" data-set-status="SKIPPED" title="Hide role">Hide role</button>
        ${W.authed && !isExampleJob(j) ? `<button class="pill-btn" data-ws="track" data-job="${esc(j.job_hash)}">Track in workspace</button>` : ''}
          </div>
        </details>
      </div>
    <div class="card-foot">
      <button class="pill-btn subtle evidence-button" data-detail>Date evidence <span aria-hidden="true">↗</span></button>
      ${availability ? `<span class="availability-note">${esc(availability)}</span>` : ''}
    </div>
  </article>`;
}

export async function renderMain(preferredHash) {
  const m = document.getElementById('main');
  const request = ++renderRequest;
  m.removeAttribute('aria-busy');
  if (S.view === 'workspace') {
    await renderWorkspace(m, request);
    return;
  }
  if (S.view === 'scout') {
    renderScoutResults(m);
    return;
  }
  const filters = searchFilters();
  const exportParams = new URLSearchParams({
    ...filters, sort: S.sort === 'match' ? 'freshest' : S.sort, min_score: 0, limit: 500,
  });
  document.getElementById('exportCsv').href = '/api/export/csv?' + exportParams;
  updateFilterSummary();

  if (S.view === 'jobs') {
    const loadingMeta = document.getElementById('resultMeta');
    if (!validSearchLength(S.q)) {
      S.loadedJobs = [];
      if (loadingMeta) loadingMeta.textContent = 'Shorten your search';
      m.innerHTML = '<div class="empty" role="alert">Use at most 160 characters and 10 search terms.</div>';
      return;
    }
    m.setAttribute('aria-busy', 'true');
    const active = document.activeElement;
    if (m.contains(active) && active.matches('[data-command="broaden"], [data-command="clear-query"], [data-command="reset"]')) {
      m.focus({preventScroll: true});
    }
    m.innerHTML = '<div class="empty">Checking current matches…<p class="saved-search-note">You can still edit or save this search.</p></div>';
    if (loadingMeta) loadingMeta.textContent = 'Loading openings...';
    const apiSort = S.sort === 'match' ? 'freshest' : S.sort;
    const groupingOverride = S.groupingOverride;
    const qs = new URLSearchParams({
      q: S.q, loc: S.loc, freshness: S.freshness, company: S.company,
      one_per_company: S.one_per_company, sort: apiSort, page: S.page,
      page_size: S.sort === 'match' && S.resumeText ? 120 : 40,
      status: 'NEW',
    });
    let res;
    try {
      res = await loadOpenings(qs);
      if (!Array.isArray(res.items) || !Number.isFinite(res.total) || !(res.page_size > 0)) {
        throw new Error('Invalid jobs response');
      }
    } catch {
      if (request !== renderRequest) return;
      S.loadedJobs = [];
      const rm = document.getElementById('resultMeta');
      if (rm) rm.textContent = 'Openings unavailable';
      m.innerHTML = '<div class="empty" role="alert">Could not load current jobs. Your search and filters are still here.<br><button class="pill-btn" style="margin-top:12px" data-command="retry">Retry jobs</button></div>';
      return;
    } finally {
      if (request === renderRequest) m.removeAttribute('aria-busy');
    }
    if (request !== renderRequest) return;
    if (res.mode === 'live_index') rememberOpeningsEntry({...filters, groupingOverride}, res.items[0]);
    if (res.mode && res.mode !== S.mode) {
      S.mode = res.mode;
      renderDock();
    }
    if (res.mode === 'live_index') {
      await refreshTrackedListings(res.items);
      if (request !== renderRequest) return;
    }
    if (res.mode === 'demo' && !(S.liveMetrics?.example_jobs > 0)) {
      S.liveMetrics = { ...S.liveMetrics, example_jobs: res.total };
    }
    renderHero();
    let items = res.items || [];
    S.loadedJobs = items;

    // Filter out locally hidden jobs in live_index mode
    if (S.mode === 'live_index') {
      items = items.filter(j => getLocalStatus(j.job_hash) !== 'SKIPPED');
    }

    const matchMap = computeMatchesForJobs(items);
    if (S.sort === 'match' && S.resumeText) {
      items = [...items].sort((a, b) => (matchMap.get(b.job_hash)?.score || 0) - (matchMap.get(a.job_hash)?.score || 0));
    }

    const rm = document.getElementById('resultMeta');
    if (rm) {
      const suffix = S.resumeText && S.sort === 'match' ? ' · Ranked by local resume keywords' : S.sort === 'match' ? ' · No resume loaded; showing recent dates first' : '';
      rm.textContent = `${(res.total || 0).toLocaleString()} matching roles${S.company ? ' at ' + S.company : ''}${suffix}`;
    }

    if (!items.length) {
      if (res.mode === 'live_index' && res.index_state !== 'ready') {
        const indexing = res.index_state === 'indexing';
        m.innerHTML = `<div class="empty" role="status">
          <strong>${indexing ? 'Indexing company listings...' : 'Live listings unavailable'}</strong>
          <p>${indexing ? 'No live listings have loaded yet. Results will appear as indexing progresses.' : 'No live listings are available in this index right now. The next successful refresh may bring results.'}
          We do not substitute example jobs. Your query, saved searches and tracker are unchanged.</p>
          <button class="pill-btn" data-command="retry-live">Check again</button>
        </div>`;
        if (rm) rm.textContent = indexing ? 'Waiting for indexed listings' : 'No live listings available';
        return;
      }
      m.innerHTML = `<div class="empty" role="status"><strong>No roles match these filters.</strong>
        <p>Try fewer words or another city. Every search word must match.</p>
        <p class="saved-search-note" id="emptySearchHint"></p>
        <div class="card-actions" style="justify-content:center;flex-wrap:wrap">
          ${S.company || S.loc || S.freshness || S.one_per_company ? '<button class="pill-btn" data-command="broaden">Keep query, clear filters</button>' : ''}
          ${S.q ? '<button class="pill-btn" data-command="clear-query">Clear query, keep filters</button>' : ''}
          ${S.q || S.company || S.loc ? '<button class="pill-btn" data-search-alert>Email me new ≤72h matches</button>' : ''}
          ${S.mode === 'live_index' ? '<a class="pill-btn" href="/companies#request-board">Request a missing company</a>' : ''}
          <button class="pill-btn" data-command="reset">Reset Filters</button>${presets}
        </div>
        <p class="saved-search-note">This only covers indexed listings, not every job available.</p></div>`;
      updateEmptySearchHint();
      return;
    }

    const totalPages = Math.max(1, Math.ceil((res.total || 0) / res.page_size));
    const cards = items.map(j => renderJobCard(j, matchMap.get(j.job_hash))).join('');
    const inspectable = items.every(j => !isExampleJob(j));
    m.innerHTML = readiness(items, matchMap) + (inspectable ? `
      <div class="openings">
        <div class="opening-list">${cards}</div>
        <aside id="inspector" aria-labelledby="inspectorTitle"></aside>
      </div>` : cards) + `
      <p class="results-note">Listing ages and work modes are signals, not hiring guarantees. Confirm availability with employers before applying.</p>
      <div class="pager tnum">
        <span>Page ${S.page} of ${totalPages}</span>
        <div class="card-actions">
          <button class="pill-btn" ${S.page<=1?'disabled':''} data-page="-1">Previous</button>
          <button class="pill-btn" ${S.page>=totalPages?'disabled':''} data-page="1">Next</button>
        </div>
      </div>`;
    if (inspectable) initInspector(preferredHash);
  } else if (S.view === 'ghost-index') {
    S.ghostData = null;
    m.innerHTML = '<div class="empty" role="status">Loading the Ghost Index...</div>';
    const qs = new URLSearchParams({
      q: S.ghostQ, sort: S.ghostSort, min_jobs: S.ghostMinJobs, limit: 500,
    });
    let data;
    try {
      // Revalidate the cached ranking against this page's publication coverage.
      const response = await fetch('/api/ghost-index?' + qs, {cache: 'no-cache'});
      if (!response.ok) throw new Error('Ghost Index request failed');
      data = await response.json();
      if (!Array.isArray(data.items) || !Number.isFinite(data.total_companies)) {
        throw new Error('Invalid Ghost Index response');
      }
    } catch {
      if (request !== renderRequest) return;
      const rm = document.getElementById('resultMeta');
      if (rm) rm.textContent = 'Ghost Index unavailable';
      m.innerHTML = '<div class="empty" role="alert">Could not load the Ghost Index. Your filters are unchanged.<br><button class="pill-btn" style="margin-top:12px" data-command="retry">Retry Ghost Index</button></div>';
      return;
    }
    if (request !== renderRequest) return;
    S.ghostData = data;
    const rm = document.getElementById('resultMeta');
    if (rm) rm.textContent = `${data.total_companies} companies ranked across ${(data.total_open_roles || 0).toLocaleString()} indexed listings`;

    const bento = `
      <div class="bento">
        <div class="bento-card"><div class="k">Companies Ranked</div><div class="v">${data.total_companies}</div><div class="sub">Direct ATS feeds</div></div>
        <div class="bento-card"><div class="k">Listings Indexed</div><div class="v">${(data.total_open_roles || 0).toLocaleString()}</div><div class="sub">Availability may change between crawls</div></div>
        <div class="bento-card"><div class="k">Fresh (≤7 Days)</div><div class="v" style="color:var(--green)">${data.overall_fresh_pct}%</div><div class="sub">Recent listing age signals</div></div>
        <div class="bento-card"><div class="k">Older / Flagged Rate</div><div class="v" style="color:var(--red)">${data.overall_ghost_pct}%</div><div class="sub">${data.ghost_count.toLocaleString()} flagged listings</div></div>
        <div class="flag-split tnum">
          <span class="signal fx-ghost">Open &gt;45d <strong>${data.stale_over45_count.toLocaleString()} (${data.stale_over45_pct}%)</strong></span>
          <span class="signal fx-refreshed">Refreshed ≤45d <strong>${data.refreshed_under45_count.toLocaleString()} (${data.refreshed_under45_pct}%)</strong></span>
          <small>Shares of all listings in this view. Refreshed means updated ≥21 days after publication, not proof of a repost.</small>
        </div>
      </div>`;

    if (!data.items.length) {
      m.innerHTML = bento + `<div class="empty">No companies match this filter yet. Try a smaller minimum or a different company name.</div>`;
      return;
    }

    const rows = data.items.map((c, i) => {
      const grade = indexGrade(c, data.generated_at);
      return `
      <tr>
        <td class="tnum" style="color:var(--text-3);font-weight:650">#${i + 1}</td>
        <td class="company-cell">
          <a class="comp-btn" href="${companyPath(c)}">${esc(c.company_name)}</a>
          ${freshRolesButton(c)}
          <small>${esc(c.domain)} · ${esc(atsLabel(c.ats_type))}</small>
        </td>
        <td><span class="grade-pill ${gradeClass(grade)}">${esc(grade)}</span></td>
        <td class="tnum" style="font-weight:650">${c.total_open}</td>
        <td class="tnum">
          <span class="bar-track"><span class="bar-fill" style="width:${Math.min(100, c.fresh_pct)}%;background:var(--green)"></span></span>
          <span style="color:var(--green);font-weight:650">${c.fresh_pct}%</span>
        </td>
        <td class="tnum">
          <span class="bar-track"><span class="bar-fill" style="width:${Math.min(100, c.ghost_pct)}%;background:var(--red)"></span></span>
          <span style="color:${c.ghost_pct > 25 ? 'var(--red)' : 'var(--text)'};font-weight:650">${c.ghost_pct}%</span>
        </td>
        <td class="tnum company-split">
          <span>Open &gt;45d: ${c.stale_over45_count} (${c.stale_over45_pct}%)</span>
          <span>Refreshed ≤45d: ${c.refreshed_under45_count} (${c.refreshed_under45_pct}%)</span>
        </td>
        <td class="tnum">${c.reposted_jobs}</td>
        <td class="tnum" style="font-weight:600">${medianLabel(c)}</td>
      </tr>`;
    }).join('');

    m.innerHTML = bento + spotlightStrip(data.items) + `
      <div class="table-wrap" role="region" aria-label="Company listing signals, scroll horizontally for more columns" tabindex="0">
        <table class="ghost-tbl">
          <thead>
            <tr>
              <th>Rank</th><th>Company</th><th>Date grade</th><th>Indexed roles</th>
              <th>Fresh (≤7d)</th><th>Older / Flagged (%)</th><th>Flagged breakdown</th><th>Updates</th><th>Median Age</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`;
  } else if (S.view === 'tracker') {
    let items = [];
    if (S.mode === 'live_index') {
      items = Object.values(S.tracker)
        .filter(v => v && v.status === S.trackerTab && v.job)
        .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
        .map(v => v.job);
    } else {
      const res = await fetch(`/api/jobs?status=${encodeURIComponent(S.trackerTab)}&page_size=100`).then(r => r.json());
      if (request !== renderRequest) return;
      items = res.items || [];
    }
    S.loadedJobs = items;
    const matchMap = computeMatchesForJobs(items);
    const rm = document.getElementById('resultMeta');
    if (rm) rm.textContent = `${items.length} ${S.trackerTab.toLowerCase()} role(s)`;
    m.innerHTML = items.length
      ? items.map(j => renderJobCard(j, matchMap.get(j.job_hash))).join('')
      : `<div class="empty">No ${S.trackerTab.toLowerCase()} roles yet. Save or mark roles from Openings to track them privately here.</div>`;
  } else {
    m.innerHTML = '<div class="empty" role="status">Loading companies...</div>';
    const qs = new URLSearchParams({ q: S.compQ, has_jobs: S.compHasJobs, page: S.page, page_size: 60 });
    let res;
    try {
      const response = await fetch('/api/companies?' + qs);
      if (!response.ok) throw new Error('Companies request failed');
      res = await response.json();
      if (!Array.isArray(res.items) || !Number.isFinite(res.total) || !(res.page_size > 0)) {
        throw new Error('Invalid companies response');
      }
    } catch {
      if (request !== renderRequest) return;
      const rm = document.getElementById('resultMeta');
      if (rm) rm.textContent = 'Companies unavailable';
      m.innerHTML = '<div class="empty" role="alert">Could not load companies. Your filters are unchanged.<br><button class="pill-btn" style="margin-top:12px" data-command="retry">Retry companies</button></div>';
      return;
    }
    if (request !== renderRequest) return;
    const rm = document.getElementById('resultMeta');
    if (rm) rm.textContent = `${(res.total || 0).toLocaleString()} company feeds`;
    const cards = (res.items || []).map(c => `
      <article class="card">
        <div class="card-top" style="align-items:center">
          ${monogram(c.name)}
          <div class="job-info">
            <span style="font-size:15px;font-weight:680">${esc(c.name)}</span>
            <span class="badge" style="margin-left:7px">${esc(atsLabel(c.ats_type))}</span>
            <div class="comp-row">${esc(c.domain)} ${c.market ? `<span class="dot-sep">·</span><span>${esc(c.market)}</span>` : ''}</div>
          </div>
          <div class="card-actions">
            ${c.jobs_found > 0 ? `<button class="pill-btn primary" data-company="${esc(c.name)}">${c.jobs_found} Openings</button>` : ''}
            <a class="pill-btn" href="${esc(referrerUrl(c.name, ''))}" target="_blank" rel="noopener noreferrer">${ICON.users} Referrers</a>
            ${safeUrl(c.career_url) ? `<a class="pill-btn" href="${safeUrl(c.career_url)}" target="_blank" rel="noopener noreferrer">Careers ${ICON.ext}</a>` : ''}
          </div>
        </div>
      </article>`).join('');
    const totalPages = Math.max(1, Math.ceil((res.total || 0) / res.page_size));
    m.innerHTML = (cards || `<div class="empty">No companies match your query.</div>`) + `
      <div class="pager tnum">
        <span>Page ${S.page} of ${totalPages}</span>
        <div class="card-actions">
          <button class="pill-btn" ${S.page<=1?'disabled':''} data-page="-1">Previous</button>
          <button class="pill-btn" ${S.page>=totalPages?'disabled':''} data-page="1">Next</button>
        </div>
      </div>`;
  }
}
