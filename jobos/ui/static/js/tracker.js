import { ICON, S, esc, toast } from './core.js';
import { displayLocation, isExampleJob, listingLinks, referrerUrl } from './feeds-metrics.js';
import { markJobStatus, statusVersion } from './job-actions.js';
import { switchView } from './search-ui.js';
import { loadLocalTracker, trackerReadError } from './storage.js';
import { STAGES, applicationCounts, duplicateRoles, isTracked } from './tracker-data.js';
import { compareOffers, openTrackerEditor } from './tracker-editor.js';
import { reviewChromeSaves } from './tracker-import.js';
import { W } from './workspace.js';

const NEXT = {SAVED: 'APPLIED', APPLIED: 'INTERVIEWING', INTERVIEWING: 'OFFER', OFFER: 'ACCEPTED'};
const FILTERS = {ALL: 'All', ...STAGES, SKIPPED: 'Hidden'};
let filter = 'ALL';

export function trackedStageButton(hash, linked = false) {
  const status = S.mode === 'live_index' && S.tracker[hash]?.status;
  if (!isTracked(status) || (status === 'SAVED' && !linked)) return '';
  return `<button type="button" class="pill-btn tracker-stage" data-tracked-role="${esc(hash)}"
    aria-label="${STAGES[status]} · View in Tracker" title="View in Tracker">${STAGES[status]}</button>`;
}

export function openTrackedRole(hash) {
  filter = 'ALL';
  switchView('tracker');
  const role = document.getElementById(`tracker-role-${hash}`);
  if (role) role.focus();
  else toast('This role is no longer in Tracker.');
}

export function openTrackerFilter(key) {
  filter = Object.hasOwn(FILTERS, key) ? key : 'ALL';
  switchView('tracker');
  document.querySelector(`[data-journey-filter="${filter}"]`)?.focus({preventScroll: true});
}

// A reminder is a local calendar day, not an ATS timestamp or an alarm.
function localDay() {
  const today = new Date();
  return [today.getFullYear(), today.getMonth() + 1, today.getDate()].map(n => String(n).padStart(2, '0')).join('-');
}

function reminder(entry, today) {
  const date = entry.journey?.followUp;
  if (!date) return '';
  const label = date < today ? 'Overdue' : date === today ? 'Due today' : 'Follow up';
  return `<span class="tracker-reminder ${date <= today ? 'due' : ''}">${label} · ${esc(date)}</span>`;
}

function trackerRow([hash, entry], duplicate, today) {
  const {job, status, chromeSave} = entry;
  const hidden = status === 'SKIPPED';
  // Unhiding returns a role to where it was hidden from: its earlier stage, or untracked in Openings.
  const restore = hidden && isTracked(entry.hiddenFrom) ? entry.hiddenFrom : null;
  const next = hidden ? restore || 'NEW' : NEXT[status];
  const advance = hidden ? (restore ? `Unhide · back to ${STAGES[restore].toLowerCase()}` : 'Unhide · show in Openings')
    : next && `Mark ${STAGES[next].toLowerCase()}`;
  const title = esc(job?.title || 'Listing details unavailable');
  const company = esc(job?.company_name);
  const place = esc(displayLocation(job?.location));
  const indexed = job && !chromeSave && !isExampleJob(job);
  const key = esc(hash);
  const label = `${title}${company ? ` at ${company}` : ''}`;
  const route = indexed && listingLinks(job);
  return `<article class="card job-card tracker-row" data-journey data-job="${key}"
      data-tracker-version="${esc(statusVersion(entry))}" aria-label="${label}">
    <div class="tracker-role">
      <button type="button" class="role-btn" id="tracker-role-${key}" data-open-role="details">${title}</button>
      <div>${[company, place].filter(Boolean).join(' · ')} ${reminder(entry, today)}</div>
      ${duplicate ? '<p class="tracker-warning">Possible duplicate application: same posting or employer and title. Check the job ID.</p>' : ''}
    </div>
    <div class="tracker-steps">
      <select class="select" data-action="stage" aria-label="Status for ${label}">
        ${hidden ? '<option value="SKIPPED" selected disabled>Hidden</option>' : ''}
        ${Object.entries(STAGES).map(([value, name]) =>
          `<option value="${value}" ${status === value ? 'selected' : ''}>${name}</option>`).join('')}
      </select>
      ${next ? `<button type="button" class="pill-btn primary" data-action="advance" data-set-status="${next}"
        ${hidden ? 'aria-description="Notes stay on this browser."' : ''}>${advance}</button>` : ''}
      <details class="job-more">
        <summary data-action="more" aria-label="More actions for ${label}"><span aria-hidden="true">⋯</span></summary>
        <div class="more-actions">
          ${!hidden ? '<button class="pill-btn" data-set-status="SKIPPED" title="Hide role">Hide role</button>'
            : !restore ? '<button class="pill-btn" data-set-status="SAVED">Unhide and save</button>' : ''}
          ${hidden && restore ? '<button class="pill-btn" data-set-status="NEW">Unhide without tracking</button>'
            : status !== 'SAVED' && !hidden ? '<button class="pill-btn" data-set-status="NEW">Remove from Tracker</button>' : ''}
          ${indexed ? `<a class="pill-btn" href="${esc(referrerUrl(job.company_name, job.location))}" target="_blank" rel="noopener noreferrer">Referrer ${ICON.ext}</a>` : ''}
          ${indexed && W.authed ? `<button class="pill-btn" data-ws="track" data-job="${key}">Track in workspace</button>` : ''}
        </div>
      </details>
    </div>
    <div class="tracker-links">
      <button class="text-action" id="tracker-details-${key}" data-open-role="details">Notes &amp; details</button>
      ${chromeSave || route?.href || route?.fallback ? `<button class="text-action" id="tracker-link-${key}" data-open-role="source">Review link</button>` : ''}
      ${indexed ? `<button class="text-action" id="tracker-date-${key}" data-open-role="source">Date evidence</button>` : ''}
      ${job ? `<span>${chromeSave ? 'Chrome save · unverified' : indexed ? 'Saved copy · check availability' : 'Example only'}</span>` : ''}
      ${status === 'SAVED' ? `<button class="icon-btn" title="Remove from Saved" aria-label="Remove from Saved" aria-pressed="true" data-action="save" data-set-status="NEW">${ICON.bookmark}</button>` : ''}
      ${['APPLIED', 'INTERVIEWING', 'OFFER'].includes(status) ? '<button class="text-action" data-action="reject" data-set-status="REJECTED">Mark rejected</button>' : ''}
    </div>
  </article>`;
}

function conversion(roles) {
  const {applied, interviewed} = applicationCounts(roles);
  const rate = applied ? `${interviewed} of ${applied} (${Math.round(100 * interviewed / applied)}%)` : 'No applications marked';
  return `<details><summary>Applied → interviewing · ${rate}</summary>
    <p>Of the postings marked Applied, this counts those later marked Interviewing.
      It includes all non-hidden roles on this browser and never assumes earlier steps from an outcome.</p></details>`;
}

export function renderTracker(main) {
  const dock = document.getElementById('dock');
  const meta = document.getElementById('resultMeta');
  if (trackerReadError) {
    S.loadedJobs = [];
    dock.replaceChildren();
    meta.textContent = 'Tracker unavailable';
    main.innerHTML = `<div class="empty" role="alert">${esc(trackerReadError)}
      <button class="pill-btn" type="button">Retry tracker</button></div>`;
    main.querySelector('button').addEventListener('click', () => {
      loadLocalTracker();
      renderTracker(main);
      main.focus();
    });
    return;
  }
  const today = localDay();
  const roles = Object.entries(S.tracker).sort(([, a], [, b]) => (b.updatedAt || 0) - (a.updatedAt || 0));
  const active = roles.filter(([, entry]) => isTracked(entry.status));
  const due = active.filter(([, entry]) => entry.journey?.followUp && entry.journey.followUp <= today);
  const duplicates = duplicateRoles(active);
  const filtered = key => key === 'ALL' ? active : key === 'DUE' ? due : roles.filter(([, entry]) => entry.status === key);
  const visible = filtered(filter);
  const tabs = {...FILTERS};
  if (due.length || filter === 'DUE') tabs.DUE = 'Follow-ups due';
  dock.innerHTML = `<div class="tracker-toolbar">
    <div role="group" aria-label="Filter applications" class="tracker-filters">
      ${Object.entries(tabs).map(([key, name]) => `
        <button class="chip ${filter === key ? 'active' : ''}" data-journey-filter="${key}" aria-pressed="${filter === key}">
          ${name}<span aria-hidden="true">${filtered(key).length}</span>
        </button>`).join('')}
    </div>
    <button class="pill-btn" id="importChrome">Import Chrome saves</button>
  </div>`;
  meta.textContent = `${visible.length} role${visible.length === 1 ? '' : 's'} · ${tabs[filter]}`;
  S.loadedJobs = visible.map(([, entry]) => entry.job).filter(Boolean);
  const empty = filter === 'DUE' ? 'No follow-ups due.' : `No ${filter === 'ALL' ? 'saved' : tabs[filter].toLowerCase()} roles yet.`;
  main.innerHTML = `<div class="tracker-list">
    ${active.length ? `<div class="tracker-insights">${conversion(active)}${compareOffers(active)}</div>` : ''}
    ${visible.map(row => trackerRow(row, duplicates.has(row[0]), today)).join('') ||
      `<div class="empty">${empty} ${!active.length ? 'Save an opening or review your Chrome saves to get started.' : ''}</div>`}
  </div>`;
  function refresh() {
    if (S.view === 'tracker' && S.mode === 'live_index') renderTracker(main);
  }
  dock.querySelector('.tracker-filters').addEventListener('click', event => {
    const button = event.target.closest('[data-journey-filter]');
    if (!button) return;
    filter = button.dataset.journeyFilter;
    refresh();
    dock.querySelector(`[data-journey-filter="${filter}"]`)?.focus({preventScroll: true});
  });
  dock.querySelector('#importChrome').addEventListener('click', event => reviewChromeSaves(event.currentTarget, () => {
    filter = 'ALL';
    refresh();
  }));
  const list = main.querySelector('.tracker-list');
  list.addEventListener('click', event => {
    const button = event.target.closest('[data-open-role]');
    if (button) openTrackerEditor(button.closest('article').dataset.job, button, refresh);
  });
  list.addEventListener('change', event => {
    const select = event.target;
    if (!select.matches('select[data-action="stage"]')) return;
    const status = select.value;
    select.value = select.querySelector('[selected]').value;
    markJobStatus(select.closest('article').dataset.job, status);
  });
}
