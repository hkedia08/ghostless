import { S } from './core.js';
import { atsTime } from './timeline.js';
import { recordedApplication } from './tracker-data.js';

const LAST_VISIT = 'ghostless_last_visit_v1';
const VIEWED = 'ghostless_viewed_v1';
export const viewLimit = 500;
let started, previous = '', recorded = false;
let viewed = new Set();
let visitWarning = '', viewWarning = '';

export function validCutoff(value) {
  return typeof value === 'string' && /T(?:[01]\d|2[0-3]):\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(value) &&
    atsTime(value) !== null;
}

function refreshViews() {
  if (viewWarning) return;
  try {
    const raw = localStorage.getItem(VIEWED);
    const ids = raw === null ? [] : JSON.parse(raw);
    if (!Array.isArray(ids) || ids.length > viewLimit ||
        !ids.every(id => typeof id === 'string' && id.length > 0 && id.length <= 128)) {
      throw new Error('Invalid viewed history');
    }
    viewed = new Set(ids);
  } catch {
    viewWarning = 'Could not read viewed history. New views will stay on this page.';
    showWarning();
  }
}

window.addEventListener('storage', event => {
  if (started && (event.key === VIEWED || event.key === null)) refreshViews();
});

// Take one snapshot per visit. Neither pagination nor a warm-up poll moves the cutoff.
export function previousVisit() {
  if (started) return previous;
  started = new Date().toISOString();
  try {
    const saved = localStorage.getItem(LAST_VISIT);
    if (saved !== null && !validCutoff(saved)) visitWarning = 'Previous visit time is invalid. It was not changed.';
    else previous = saved || '';
  } catch {
    visitWarning = 'Browser storage is unavailable for visit times.';
  }
  refreshViews();
  return previous;
}

export function activityWarning() {
  return [visitWarning, viewWarning].filter(Boolean).join(' ');
}

function showWarning() {
  const notice = document.getElementById('activityWarning');
  if (notice) notice.textContent = activityWarning();
}

export function recordVisit() {
  if (!started || recorded || visitWarning) return;
  recorded = true;
  try {
    const latest = localStorage.getItem(LAST_VISIT);
    if (latest !== null && !validCutoff(latest)) {
      visitWarning = 'Previous visit time is invalid. It was not changed.';
      showWarning();
    } else if (latest === null || Date.parse(latest) < Date.parse(started)) {
      localStorage.setItem(LAST_VISIT, started);
    }
  } catch {
    visitWarning = 'Could not save this visit. The previous visit time was not changed.';
    showWarning();
  }
}

export function rememberViewed(row) {
  const id = row?.dataset.job;
  if (S.view !== 'jobs' || S.mode !== 'live_index' || !id || id.length > 128) return;
  refreshViews();
  viewed.delete(id);
  viewed.add(id);
  if (viewed.size > viewLimit) viewed.delete(viewed.values().next().value);
  if (viewWarning) return;
  try {
    localStorage.setItem(VIEWED, JSON.stringify([...viewed]));
  } catch {
    viewWarning = 'Could not save viewed history. New views will stay on this page.';
    showWarning();
  }
}

export function hiddenInBrowser(id, entry) {
  return entry?.status === 'SKIPPED' || (S.hideViewed && viewed.has(id)) ||
    (S.hideSaved && entry?.status === 'SAVED') || (S.hideApplied && recordedApplication(entry));
}
