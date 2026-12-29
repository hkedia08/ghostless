import { S, esc, pingEvent } from './core.js';
import {
  atsLabel, earlierListing, employerContext, freshnessBadge, hasAtsDate, historySignals, isExampleJob, listingAge, listingLinks, locationLabel,
  monogram, observationHistory, paySummary, salaryLabel, sourceCheckExplanation, sourceCheckNote
} from './feeds-metrics.js';
import { getLocalStatus, savedComparison, trackerKey } from './storage.js';
import { markJobStatus } from './job-actions.js';
import { copyText, openJobDetail } from './drawers.js';
import { dateLabel, listingDates, listingTimeline, timestampLabel } from './timeline.js';
import { trackedStageButton } from './tracker.js';
import { W } from './workspace.js';

const desktop = matchMedia('(min-width: 1024px)');

function copyReceipt(job) {
  const dates = listingDates(job);
  const days = !earlierListing(job) && hasAtsDate(job, dates) ? listingAge(job) : null;
  const {published, updated, first} = dates;
  const basis = published !== null ? 'posting' : updated !== null ? 'update only' : 'Workday relative age';
  const {href, reference} = listingLinks(job);
  const link = href ? new URL(job.url).href : '';
  const text = [
    `Ghostless X-Ray · ${job.title} at ${job.company_name}`,
    paySummary(job),
    `Employer posted: ${dateLabel(published)} · ATS update: ${dateLabel(updated)} (UTC)`,
    `First observed by Ghostless: ${timestampLabel(first)}`,
    sourceCheckExplanation(job), historySignals(job),
    `Age signal: ${days === null ? 'Unknown' : `${days}${job.age_clamped ? '+' : ''}d (${basis})`} · ${atsLabel(job.ats_type)}`,
    'ATS date signals, not proof of fake jobs. Updates can be edits or syncs. A matching title and location may be a different role.',
    reference ? `Posting reference: ${reference}` : '', link,
  ].filter(Boolean).join('\n');
  pingEvent('copy_summary');
  return copyText(text, 'X-Ray receipt copied');
}

function showInspector(panel, job) {
  const {href, reference, fallback, review, label} = listingLinks(job);
  const note = sourceCheckNote(job);
  const key = trackerKey(job);
  const saved = (S.mode === 'live_index' ? getLocalStatus(key) : job.status) === 'SAVED';
  panel.innerHTML = `
    <div class="inspector-header">
      <h2 id="inspectorTitle">Ghost X-Ray</h2>
      <span class="key-hint"><kbd>J</kbd> <kbd>K</kbd> Navigate</span>
    </div>
    <div class="inspector-body">
      <div class="inspector-source">${monogram(job.company_name)}
        <strong>${esc(job.company_name)}</strong><span class="badge">${esc(atsLabel(job.ats_type))}</span>
      </div>
      <h3 aria-live="polite">${esc(job.title)}</h3>
      <div class="comp-row">${locationLabel(job)}</div>
      ${employerContext(job)}
      <div class="job-signals">${freshnessBadge(job)}${salaryLabel(job, true)}</div>
      ${listingTimeline(job, !earlierListing(job))}
      <p class="inspector-note">${esc(note || 'Verified in the feed, not a guarantee of hiring.')}
        ${reference ? `Posting reference: ${esc(reference)}.` : ''} ${fallback}</p>
      <div class="inspector-actions">
        ${href ? `<a class="pill-btn${review ? '' : ' primary'}" href="${href}" target="_blank" rel="noopener noreferrer" data-event="apply">${review ? label : 'Direct Apply'} <span aria-hidden="true">↗</span><span class="sr-only"> (opens in a new tab)</span></a>`
          : '<span>Link unavailable</span>'}
        ${W.authed ? `<button class="pill-btn" data-ws="track" data-job="${esc(job.job_hash)}" title="Save to Workspace">Save / Track</button>`
          : trackedStageButton(key, key !== job.job_hash) || `<button class="pill-btn" data-inspector-save aria-pressed="${saved}" title="Save on this browser">${saved ? 'Saved locally' : 'Save / Track'}</button>`}
        <button class="pill-btn" data-copy-receipt>Copy X-Ray Receipt</button>
      </div>
      ${savedComparison(job)}${observationHistory(job)}
    </div>`;
  panel.querySelector('[data-copy-receipt]').addEventListener('click', () => copyReceipt(job));
  panel.querySelector('[data-inspector-save]')?.addEventListener('click', () =>
    markJobStatus(job.job_hash, saved ? 'NEW' : 'SAVED'));
  const template = document.getElementById('companyAlert').content.querySelector('form');
  if (template && S.mode === 'live_index' && !note && listingDates(job).published !== null) {
    const form = template.cloneNode(true);
    form.dataset.value = job.company_name;
    form.querySelector('strong').textContent = `Get fresh ≤72h roles at ${job.company_name}`;
    form.elements.email.setAttribute('aria-label', 'Company alert email');
    form.querySelector('button').disabled = false;
    panel.append(form);
  }
  panel.scrollTop = 0;
}

function selectRow(row) {
  const panel = document.getElementById('inspector');
  if (!panel || !row?.isConnected) return;
  const job = S.loadedJobs.find(item => item.job_hash === row.dataset.job);
  if (!job || isExampleJob(job)) return;
  const current = document.querySelector('.opening-list [aria-current="true"]');
  if (row === current && panel.hasChildNodes()) return;
  current?.removeAttribute('aria-current');
  row.setAttribute('aria-current', 'true');
  if (desktop.matches) showInspector(panel, job);
}

export function initInspector(preferredHash) {
  const rows = document.querySelectorAll('.opening-list .job-card');
  const preferred = preferredHash && [...rows].find(row => row.dataset.job === preferredHash);
  selectRow(preferred || rows[0]);
}

desktop.addEventListener('change', () => {
  const panel = document.getElementById('inspector');
  if (!panel) return;
  if (desktop.matches) selectRow(document.querySelector('.opening-list [aria-current="true"]'));
  else panel.replaceChildren();
});

export function navigateRows(event) {
  if (S.view !== 'jobs' || !['j', 'k', 'ArrowDown', 'ArrowUp'].includes(event.key) ||
      event.target.closest('details[open]')) return;
  const rows = [...document.querySelectorAll('.opening-list .job-card')];
  if (!rows.length) return;
  event.preventDefault();
  const current = rows.findIndex(row => row.hasAttribute('aria-current'));
  const delta = event.key === 'j' || event.key === 'ArrowDown' ? 1 : -1;
  const next = rows[Math.max(0, Math.min(rows.length - 1, current + delta))];
  selectRow(next);
  next.querySelector('.role-btn').focus({preventScroll: true});
  next.scrollIntoView({block: 'nearest'});
}

export function activateRow(target) {
  const row = target.closest('.opening-list .job-card');
  if (!row || (target.closest('button, a, details') && !target.closest('[data-detail]'))) return false;
  selectRow(row);
  if (!desktop.matches || target.closest('.evidence-button, [data-review-link]')) {
    const guestRow = !desktop.matches && !W.authed && S.mode === 'live_index' ? row : null;
    openJobDetail(row.dataset.job, target.closest('[data-detail]') || row.querySelector('.role-btn'), guestRow);
  }
  return true;
}
