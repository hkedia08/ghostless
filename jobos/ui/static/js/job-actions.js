import { indexGrade, loadCompanyOptions, loadLiveMetrics, monogram } from './feeds-metrics.js';
import { S, esc, pingEvent, publicBase, toast } from './core.js';
import { replaceDiscovery } from './discovery.js';
import { renderMain } from './results.js';
import { cancelPendingSearch, renderDock, switchView } from './search-ui.js';
import { scoutRun } from './career-scout.js';
import { trackerKey, updateLocalTracker } from './storage.js';
import { openSheet } from './drawers.js';
import { STAGES, duplicatePosting, isTracked, stageFields } from './tracker-data.js';
import { openTrackerFilter } from './tracker.js';

export async function retryLiveJobs() {
  try {
    await loadLiveMetrics();
    await loadCompanyOptions();
  } catch {
    toast('Index status could not be refreshed. Retrying listings.');
  }
  await renderMain();
}

export function resetFilters() {
  cancelPendingSearch();
  replaceDiscovery();
  S.q = ''; S.loc = ''; S.company = ''; S.freshness = 'no_ghost'; S.groupingOverride = null; S.page = 1;
  S.sort = 'freshest'; S.filtersOpen = false;
  renderDock(); renderMain();
  document.querySelector('#filtersPanel > summary')?.focus();
}

export function tryCitySearch() {
  S.q = 'engineer Hyderabad'; S.loc = 'india'; S.company = ''; S.freshness = 'no_ghost';
  S.groupingOverride = null; S.sort = 'freshest'; S.page = 1;
  cancelPendingSearch();
  renderDock(); renderMain();
  document.getElementById('searchInput')?.focus();
}

export function broadenSearch() {
  replaceDiscovery();
  S.loc = ''; S.company = ''; S.freshness = ''; S.one_per_company = false; S.page = 1;
  cancelPendingSearch();
  renderDock(); renderMain();
}

export function filterByCompany(name) {
  S.company = name;
  switchView('jobs');
}

export function medianLabel(c) {
  return Number.isFinite(c.median_days_open) ? `${c.median_days_open}d` : 'Unknown';
}

// The ranking can load before the mode request. Only a public snapshot has company profiles.
const hasProfiles = !!document.querySelector('meta[name="ghostless-grade-limits"][data-snapshot]');
export function companyPath(c) {
  if (!hasProfiles || !c.slug) return '/?company=' + encodeURIComponent(c.company_name) + '&freshness=';
  return '/companies/' + encodeURIComponent(c.slug);
}

export function freshRolesButton(c) {
  if (!(c.fresh_72h_count > 0 || c.fresh_count > 0)) return '';
  const filter = (c.fresh_tier_count ?? c.fresh_72h_count) > 0 ? 'fresh_72h' : '7d';
  return `<button class="text-action" data-company="${esc(c.company_name)}" data-fresh="${filter}">${filter === '7d' ? 'Roles ≤7d' : 'Fresh roles'}</button>`;
}

export function spotlightStrip(items) {
  const candidates = items.filter(c => c.total_open >= 10);
  const fresh = candidates.filter(c => c.fresh_count > 0).sort((a, b) =>
    b.fresh_pct - a.fresh_pct || b.fresh_72h_pct - a.fresh_72h_pct || b.total_open - a.total_open);
  const older = candidates.filter(c => Number.isFinite(c.median_days_open)).sort((a, b) =>
    b.median_days_open - a.median_days_open || b.reposted_jobs - a.reposted_jobs);
  const maxAge = Math.max(1, older[0]?.median_days_open || 0);
  function panel(list, isFresh, title, description) {
    const entries = list.slice(0,4).map(c => {
      const width = isFresh ? c.fresh_pct : 100 * c.median_days_open / maxAge;
      const detail = isFresh ? `${medianLabel(c)} median` : `${c.reposted_jobs} with updates`;
      return `<a class="spot-entry" href="${companyPath(c)}">${monogram(c.company_name)}
        <span class="spot-name">${esc(c.company_name)}<small>${detail}</small></span>
        <span class="bar-track" aria-hidden="true"><span class="bar-fill" style="width:${Math.min(100, width)}%"></span></span>
        <b>${isFresh ? `${c.fresh_pct}%` : medianLabel(c)}</b></a>`;
    }).join('');
    return `<section class="spotlight ${isFresh ? 'fresh' : 'older'}"><h2>${title}</h2><p>${description}</p>
      ${entries || '<p class="empty">No qualifying listings in these results.</p>'}</section>`;
  }
  return `<div class="spotlights">
    ${panel(fresh, true, 'Recent age signals (≥10 roles)', 'Unflagged share ≤7d. Partial or failed feeds can include earlier observations.')}
    ${panel(older, false, 'Longest-Sitting &amp; Reposted Pipelines (≥10 roles)', 'Median age. Updates may be edits, not reposts.')}
  </div>`;
}

export function statusVersion(entry) {
  return entry?.statusVersion || entry?.status || 'NEW';
}

export async function undoHide() {
  const hide = S.undoHide;
  S.undoHide = null;
  if (!hide) return;
  if (S.tracker[hide.key]?.statusVersion !== hide.version) {
    toast('This role changed in another tab. Check Tracker → Hidden.');
    return renderMain();
  }
  await markJobStatus(hide.key, hide.previous, hide.version);
  const card = document.querySelector(`.job-card[data-job="${CSS.escape(hide.hash)}"] .role-btn`);
  (card || document.getElementById('main')).focus({preventScroll: !card});
}

export function openHiddenRoles() {
  S.undoHide = null;
  openTrackerFilter('SKIPPED');
}

export async function setGuestStatus(jobHash, status, { job, expected, undoVersion }) {
  if (!isTracked(status) && !['NEW', 'SKIPPED'].includes(status)) {
    toast('Unknown tracker status. No changes saved.');
    return false;
  }
  const run = S.view === 'scout' ? scoutRun : null;
  const fromTracker = S.view === 'tracker';
  const freshSave = status === 'SAVED' && !undoVersion && (run || S.view === 'jobs');
  let previous, before, conflict = false;
  const saved = await updateLocalTracker(jobHash, (entry, tracker) => {
    if (run && scoutRun !== run) return null;
    if (statusVersion(entry) !== expected) {
      conflict = true;
      return null;
    }
    previous = entry?.status || 'NEW';
    if (!undoVersion && previous === 'NEW' && (isTracked(status) || status === 'SKIPPED')) {
      const other = duplicatePosting(tracker, job);
      if (other) {
        toast(`Duplicate posting. Already in Tracker: ${STAGES[other.status] || 'Hidden'}.`);
        return null;
      }
    }
    if (!undoVersion && !fromTracker && isTracked(previous) && previous !== 'SAVED' &&
        (status === 'SAVED' || status === 'APPLIED')) {
      toast(`Already tracked: ${STAGES[previous]}. Change the status in Tracker.`);
      return null;
    }
    before = {applicationEvidence: entry?.applicationEvidence, hiddenFrom: entry?.hiddenFrom};
    const fields = undoVersion && run?.undo?.version === undoVersion ? run.undo.before : stageFields(entry, status);
    return {
      ...entry, ...fields, status, statusVersion: crypto.randomUUID(),
      job: freshSave ? job : entry?.job || job, updatedAt: Date.now(),
    };
  });
  if (conflict) {
    if (run && scoutRun === run) run.undo = null;
    toast('Tracker status changed in another tab. Latest status loaded; review it before retrying.');
  } else if (saved) {
    if (run && scoutRun === run) run.undo = undoVersion ? null : {jobHash, previous, before, version: saved.statusVersion};
    const unhidden = previous === 'SKIPPED';
    toast(status === 'SAVED' ? (unhidden ? 'Unhidden and saved' : 'Saved locally in browser')
      : status === 'SKIPPED' ? 'Hidden from your view'
      : status === 'NEW' ? (unhidden ? 'Unhidden · notes kept' : 'Status cleared')
      : `${unhidden ? 'Unhidden · ' : 'Marked '}${STAGES[status]} (browser-local)`);
  }
  // Truthy on a save or a refreshed conflict; only this tab's own write is returned as the entry.
  return saved || conflict;
}

export async function markJobStatus(jobHash, status, undoVersion) {
  const active = document.activeElement;
  const inspectorSave = active.matches('[data-inspector-save]');
  const card = active.closest('[data-job]');
  const action = card?.dataset.job === jobHash ? active.dataset.action || 'more' : null;
  const job = S.loadedJobs.find(j => j.job_hash === jobHash) || (S.tracker[jobHash] && S.tracker[jobHash].job);
  const rendered = document.querySelector(`article[data-job="${CSS.escape(jobHash)}"]`);
  const key = status === 'SKIPPED' && job && !undoVersion ? trackerKey(job) : jobHash;
  if (S.mode === 'live_index' || rendered?.hasAttribute('data-journey')) {
    const expected = undoVersion || rendered?.dataset.trackerVersion || statusVersion(S.tracker[key]);
    const previous = S.tracker[key]?.status || 'NEW';
    const index = S.loadedJobs.findIndex(item => item.job_hash === jobHash);
    const written = await setGuestStatus(key, status, {job, expected, undoVersion});
    if (!written) return;
    // Offer an in-place undo only for this tab's own hide from Openings, never another tab's write.
    S.pendingHide = S.view === 'jobs' && status === 'SKIPPED' && !undoVersion && written !== true
      ? {key, hash: jobHash, previous, version: written.statusVersion, title: job?.title || 'role', index, query: S.openingsQuery}
      : null;
  } else {
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(jobHash)}/status`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status }),
      });
      if (!response.ok) throw new Error('Status request failed');
      const result = await response.json();
      if (result?.ok !== true || result.client_only || result.job_hash !== jobHash || result.status !== status) {
        throw new Error('Status not confirmed');
      }
    } catch {
      toast('Could not confirm the status change. Refresh and try again.');
      return;
    }
    toast(`Moved to ${status}`);
    await loadLiveMetrics().catch(() => toast('Status saved. Counts could not be refreshed.'));
  }
  await renderMain(jobHash, {reusePage: S.view === 'jobs' && key !== jobHash});
  if (inspectorSave && document.activeElement === document.body) {
    document.querySelector('[data-inspector-save]')?.focus({preventScroll: true});
  }
  const undo = S.undoHide?.version === S.tracker[key]?.statusVersion && document.querySelector('[data-command="undo-hide"]');
  if (undo && document.activeElement === document.body) undo.focus();
  if (action && document.activeElement === document.body) {
    const target = document.querySelector(`[data-job="${CSS.escape(jobHash)}"] [data-action="${action}"]`)
      || document.querySelector(`[data-job="${CSS.escape(jobHash)}"] [data-action="stage"]`)
      || document.querySelector('#main .role-btn') || document.getElementById('main');
    target.focus({ preventScroll: !rendered?.hasAttribute('data-journey') });
  }
}

/* ---- Shareable Ghost Report (Viral Markdown Card) ---- */
export async function copyShareableGhostReport() {
  let data = S.ghostData;
  if (!data) {
    try {
      const response = await fetch('/api/ghost-index?sort=ghost_pct&min_jobs=5&limit=100', {cache: 'no-cache'});
      if (!response.ok) throw new Error('Ghost report request failed');
      data = await response.json();
      if (!Array.isArray(data.items) || !Number.isFinite(data.total_companies)) throw new Error('Invalid Ghost report');
    } catch {
      toast('Ghost report unavailable. Retry the Ghost Index before copying.');
      return;
    }
  }
  const items = data.items || [];
  const worst = [...items].sort((a, b) => b.ghost_pct - a.ghost_pct).slice(0, 5);
  const cleanest = [...items].sort((a, b) => (a.ghost_pct - b.ghost_pct) || (b.fresh_pct - a.fresh_pct)).slice(0, 5);
  const dateStr = new Date().toISOString().slice(0, 10);

  const lines = [
    `# Ghostless Ghost Index Report (${dateStr})`,
    `Indexed **${(data.total_open_roles || 0).toLocaleString()}** listings across **${data.total_companies}** companies.`,
    `Recent age signals (≤7d): **${data.overall_fresh_pct}%** | Older / flagged: **${data.overall_ghost_pct}%**`,
    `Open >45d: ${data.stale_over45_count} (${data.stale_over45_pct}%) · Refreshed ≤45d (≥21d update gap): ${data.refreshed_under45_count} (${data.refreshed_under45_pct}%)`,
    `ATS date heuristics only, not proof of ghost jobs or active hiring. The index may include labeled illustrative examples.`,
    ``,
    `### Most Recent Date Signals`,
    ...cleanest.map((c, i) => `${i + 1}. **${c.company_name}** (${indexGrade(c, data.generated_at)}) — ${c.total_open} listings · ${c.fresh_pct}% recent · ${c.ghost_pct}% older / flagged · ${medianLabel(c)} median`),
    ``,
    `### Highest Older / Flagged Rates`,
    ...worst.map((c, i) => `${i + 1}. **${c.company_name}** (${indexGrade(c, data.generated_at)}) — ${c.total_open} listings · ${c.ghost_pct}% older / flagged · ${medianLabel(c)} median`),
    ``,
    `Live index & free local resume matcher: ${publicBase}`,
  ];
  const report = lines.join('\n');
  try {
    await navigator.clipboard.writeText(report);
    toast('Shareable Ghost Report copied (Markdown ready for X / Reddit / HN)');
  } catch {
    openSheet('Shareable Ghost Report', 'Copy the report below', `<textarea class="resume-area" rows="16">${esc(report)}</textarea>`);
  }
  pingEvent('ghost_report');
}
