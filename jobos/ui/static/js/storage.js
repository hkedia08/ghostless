import { LS_KEYS, S, esc, pingEvent, toast } from './core.js';
import { cancelPendingSearch, switchView } from './search-ui.js';

/* ---- 100% Browser-Local Visitor Tracker ---- */
function readLocalTracker() {
  const tracker = JSON.parse(localStorage.getItem(LS_KEYS.tracker) || '{}');
  if (!tracker || typeof tracker !== 'object' || Array.isArray(tracker) ||
      !Object.values(tracker).every(entry => entry && typeof entry === 'object' &&
        ['NEW', 'SAVED', 'APPLIED', 'SKIPPED'].includes(entry.status))) {
    throw new Error('Invalid tracker');
  }
  return tracker;
}

export const lockHelp = 'Saving requires Web Locks. Use HTTPS or localhost in a supported browser. Search still works.';

export function withBrowserLock(key, write) {
  if (!navigator.locks) return Promise.reject(new Error('Browser storage lock unavailable'));
  return navigator.locks.request(key, write);
}

export function loadLocalTracker() {
  try {
    S.tracker = readLocalTracker();
  } catch {
    toast('Tracker could not be read. Existing browser data was not changed.');
  }
  updateTrackerBadge();
}
export async function updateLocalTracker(jobHash, mutate) {
  try {
    return await withBrowserLock(LS_KEYS.tracker, () => {
      let tracker;
      try { tracker = readLocalTracker(); }
      catch {
        toast('Tracker could not be read. Existing browser data was not changed.');
        return null;
      }
      const next = mutate(tracker[jobHash]);
      if (next) {
        tracker[jobHash] = next;
        localStorage.setItem(LS_KEYS.tracker, JSON.stringify(tracker));
      }
      S.tracker = tracker;
      updateTrackerBadge();
      return next || null;
    });
  } catch {
    toast(navigator.locks ? 'Tracker could not be saved. Previous roles and notes were kept. Retry in a browser with shared storage access.' : lockHelp);
    return null;
  }
}
export function getLocalStatus(jobHash) {
  return (S.tracker[jobHash] && S.tracker[jobHash].status) || 'NEW';
}
export function getLocalNotes(jobHash) {
  return (S.tracker[jobHash] && S.tracker[jobHash].notes) || '';
}
function updateTrackerBadge() {
  const vals = Object.values(S.tracker);
  const cnt = vals.filter(v => v && (v.status === 'SAVED' || v.status === 'APPLIED')).length;
  const el = document.getElementById('cnt-tracker');
  if (el) el.textContent = cnt;
}

/* ---- Browser-local saved search criteria, never cached job results ---- */
export function searchFilters(source = S) {
  return {
    q: source.q.trim(), loc: source.loc, company: source.company,
    freshness: source.freshness, one_per_company: !source.company && source.one_per_company, sort: source.sort,
  };
}

function validSearchFilters(f) {
  return f && typeof f.q === 'string' && typeof f.company === 'string' &&
    ['', 'india', 'us', 'europe', 'remote'].includes(f.loc) &&
    ['', 'no_ghost', 'fresh_72h', '7d', 'ghost'].includes(f.freshness) &&
    typeof f.one_per_company === 'boolean' && ['freshest', 'match', 'score'].includes(f.sort);
}

export function loadSavedSearches() {
  try {
    const raw = localStorage.getItem(LS_KEYS.searches);
    const data = raw === null ? { version: 1, items: [] } : JSON.parse(raw);
    if (!data || data.version !== 1 || !Array.isArray(data.items) ||
        !data.items.every(item => item && typeof item.id === 'string' && validSearchFilters(item.filters)) ||
        new Set(data.items.map(item => item.id)).size !== data.items.length) {
      throw new Error('Invalid saved searches');
    }
    S.savedSearches = data.items.map(item => ({ id: item.id, filters: searchFilters(item.filters) }));
    S.savedSearchError = '';
    return true;
  } catch {
    S.savedSearchError = 'Saved searches could not be read. Browser storage may be blocked or the saved data is damaged. Existing data has not been changed.';
    return false;
  }
}

function persistSavedSearches(items) {
  try {
    localStorage.setItem(LS_KEYS.searches, JSON.stringify({ version: 1, items }));
    S.savedSearches = items;
    S.savedSearchError = '';
    return true;
  } catch {
    S.savedSearchError = 'Changes could not be saved. Browser storage may be full or blocked. Your saved searches have not been changed. Free space or allow site storage, then try again.';
    return false;
  }
}

function searchSummary(f) {
  const locations = { '': 'All locations', india: 'India', us: 'US', europe: 'Europe', remote: 'Remote' };
  const ages = { '': 'All ages', no_ghost: 'Hide older / flagged', fresh_72h: 'Recent (0-3d)', '7d':'Fresh ≤7d', ghost: 'Older / flagged only' };
  const sorts = { freshest: 'Recent date first', match: 'Keyword match (uses local resume)', score: 'Listing priority (not personal fit)' };
  return [f.q || 'All roles', locations[f.loc], f.company || 'All companies', ages[f.freshness],
    f.one_per_company ? '1 per company' : 'All roles per company', sorts[f.sort]].join(' · ');
}

export function renderSavedSearches() {
  const el = document.getElementById('savedSearches');
  if (!el) return;
  el.innerHTML = `
    <div class="saved-search-header">
      <span class="saved-search-note" id="savedSearchStatus" role="status"></span>
    <details class="saved-searches" ${S.savedSearches.length || S.savedSearchError ? 'open' : 'hidden'}>
      <summary>Saved searches (${S.savedSearches.length})</summary>
      <p class="saved-search-note">Reopen saved searches here, choose Email alerts for fresh matches, or sync Scouts in Workspace.</p>
      ${S.savedSearchError ? `<p class="saved-search-note saved-search-error" role="alert">${esc(S.savedSearchError)}</p><button class="pill-btn" data-command="retry-storage">Retry storage</button>` : ''}
      ${!S.savedSearchError && !S.savedSearches.length ? '<p class="saved-search-note">No saved searches yet. Choose your query and filters, then save this search.</p>' : ''}
      <ul class="saved-search-list">
        ${S.savedSearches.map((item, i) => `<li class="saved-search-row">
          <button class="pill-btn restore-search" data-restore="${i}" aria-label="Reopen ${esc(searchSummary(item.filters))}">${esc(searchSummary(item.filters))}</button>
          <button class="pill-btn" data-remove="${i}" aria-label="Remove ${esc(searchSummary(item.filters))}">Remove</button>
        </li>`).join('')}
      </ul>
    </details>
    </div>`;
}

export function saveCurrentSearch() {
  if (!loadSavedSearches()) { renderSavedSearches(); return; }
  const filters = searchFilters();
  if (S.savedSearches.some(item => JSON.stringify(item.filters) === JSON.stringify(filters))) {
    renderSavedSearches();
    document.getElementById('savedSearchStatus').textContent = 'This search is already saved.';
    return;
  }
  const saved = persistSavedSearches([...S.savedSearches, {
    id: crypto.getRandomValues(new Uint32Array(4)).join('-'), filters,
  }]);
  renderSavedSearches();
  if (saved) {
    document.getElementById('savedSearchStatus').textContent = 'Search saved on this browser.';
    pingEvent('saved_search');
  }
}

export function restoreSavedSearch(index) {
  const item = S.savedSearches[index];
  if (!item) return;
  cancelPendingSearch();
  Object.assign(S, item.filters);
  switchView('jobs');
  document.getElementById('searchInput')?.focus();
  document.getElementById('savedSearchStatus').textContent = 'Search restored.';
}

export function removeSavedSearch(index) {
  const id = S.savedSearches[index]?.id;
  if (!id || !loadSavedSearches()) { renderSavedSearches(); return; }
  const saved = persistSavedSearches(S.savedSearches.filter(item => item.id !== id));
  renderSavedSearches();
  if (saved) {
    document.getElementById('savedSearchStatus').textContent = 'Saved search removed.';
    document.querySelector('#savedSearches .restore-search, #savedSearches button')?.focus();
    if (!S.savedSearches.length) document.querySelector('.save-search')?.focus();
  }
}
