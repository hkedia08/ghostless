import { LS_KEYS, S, SKILL_LEXICON, esc, pingEvent, toast } from './core.js';
import { listingLinks, workdayReference } from './feeds-metrics.js';
import { cancelPendingSearch, switchView } from './search-ui.js';
import { atsTime } from './timeline.js';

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
async function writeTracker(mutate) {
  try {
    return await withBrowserLock(LS_KEYS.tracker, () => {
      let tracker;
      try { tracker = readLocalTracker(); }
      catch {
        toast('Tracker could not be read. Existing browser data was not changed.');
        return null;
      }
      const next = mutate(tracker);
      if (next) localStorage.setItem(LS_KEYS.tracker, JSON.stringify(tracker));
      S.tracker = tracker;
      updateTrackerBadge();
      return next || null;
    });
  } catch {
    toast(navigator.locks ? 'Tracker could not be saved. Previous roles and notes were kept. Retry in a browser with shared storage access.' : lockHelp);
    return null;
  }
}
export function updateLocalTracker(jobHash, mutate) {
  return writeTracker(tracker => {
    const next = mutate(tracker[jobHash]);
    if (next) tracker[jobHash] = next;
    return next;
  });
}

function newerObservation(entry, job) {
  const saved = entry?.job;
  if (!saved || !['SAVED', 'APPLIED'].includes(entry.status) || saved.job_hash !== job.job_hash ||
      saved.company_name !== job.company_name || saved.ats_type !== job.ats_type) return false;
  const previous = atsTime(saved.last_seen_at);
  const seen = atsTime(job.last_seen_at);
  if (previous === null || seen === null || seen <= previous || seen !== atsTime(job.source_last_checked_at) ||
      job.source_fail_streak > 0 || !(job.source_health_ok === 1 || job.source_truncated === 1)) return false;
  const {href, reference, review} = listingLinks(job);
  return !review && !!href && (job.ats_type !== 'workday' || (!!reference && reference === workdayReference(saved)));
}

// Reuse public rows already returned to Openings. Recheck inside one lock; don't reorder or resave the user's entries.
export function refreshTrackedListings(items) {
  const updates = items.filter(job => newerObservation(S.tracker[job.job_hash], job));
  if (!updates.length) return;
  return writeTracker(tracker => {
    let changed = false;
    for (const job of updates) {
      const entry = tracker[job.job_hash];
      if (!newerObservation(entry, job)) continue;
      entry.job = job;
      changed = true;
    }
    return changed;
  });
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

function validSearchCriteria(f) {
  return f && typeof f.q === 'string' && typeof f.company === 'string' &&
    ['', 'india', 'us', 'europe', 'remote'].includes(f.loc) &&
    ['', 'no_ghost', 'fresh_72h', '7d', 'ghost'].includes(f.freshness) &&
    ['freshest', 'match', 'score'].includes(f.sort);
}

function isOpeningsEntry(params) {
  return location.pathname === '/' && !location.hash.startsWith('#verify=') &&
    !['scout', 'resume', 'workspace', 'signin'].some(key => params.has(key));
}

function validEntry(f) {
  return validSearchCriteria(f) && [null, true, false].includes(f.groupingOverride) &&
    Array.from(f.q).length <= 160 && f.q.split(/\s+/).length <= 10 && f.company.length <= 160 &&
    !/[@:/\\?=&\x00-\x1f\x7f]|\d{6}|\bwww\./i.test(`${f.q} ${f.company}`);
}

export function restoreOpeningsEntry(params) {
  if (!isOpeningsEntry(params)) return;
  const entry = history.state?.openings;
  if (!validEntry(entry)) return;
  const {q, company, loc, freshness, sort, groupingOverride} = entry;
  Object.assign(S, {q, company, loc, freshness, sort, groupingOverride});
}

// Keep only public listing words or known search terms, never arbitrary form text.
const searchWords = new Set([...SKILL_LEXICON,
  'software engineer engineering developer intern internship new grad swe sde ai ml india us europe remote',
  'bangalore bengaluru gurgaon gurugram hyderabad pune chennai mumbai noida delhi kolkata',
].join(' ').split(' '));

export function rememberOpeningsEntry(filters, sample) {
  if (!isOpeningsEntry(new URLSearchParams(location.search))) return;
  const {q, company, loc, freshness, sort, groupingOverride} = filters;
  const publicWords = new Set([sample?.title, sample?.location, sample?.company_name, sample?.department, sample?.domain]
    .join(' ').toLowerCase().split(/[^\p{L}\p{N}+#-]+/u));
  const knownQuery = !q || q.toLowerCase().split(/\s+/).every(word => searchWords.has(word) || publicWords.has(word));
  const knownCompany = !company || sample?.company_name === company || S.companyOptions.some(c => c.name === company);
  const openings = validEntry(filters) && knownQuery && knownCompany ? {q, company, loc, freshness, sort, groupingOverride} : null;
  try {
    history.replaceState({...history.state, openings}, '');
  } catch (error) {
    if (!['SecurityError', 'DataCloneError'].includes(error.name)) throw error;
    toast('This browser could not keep the filters for reload.');
  }
}

export function loadSavedSearches() {
  try {
    const raw = localStorage.getItem(LS_KEYS.searches);
    const data = raw === null ? { version: 1, items: [] } : JSON.parse(raw);
    if (!data || data.version !== 1 || !Array.isArray(data.items) ||
        !data.items.every(item => item && typeof item.id === 'string' && validSearchCriteria(item.filters) &&
          typeof item.filters.one_per_company === 'boolean') ||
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

function hasSavedSearch(filters) {
  const current = JSON.stringify(filters);
  return S.savedSearches.some(item => JSON.stringify(item.filters) === current);
}

export function updateEmptySearchHint() {
  const hint = document.getElementById('emptySearchHint');
  if (!hint) return;
  hint.hidden = !!S.savedSearchError;
  hint.textContent = hasSavedSearch(searchFilters())
    ? 'Reopen this saved search later to check for new matches.'
    : 'Choose Save this search to check again later. Saved roles go to Tracker.';
}

function savedSearchRow({filters: f}, i) {
  const locations = { '': 'All locations', india: 'India', us: 'US', europe: 'Europe', remote: 'Remote' };
  const ages = { '': 'All ages', no_ghost: 'Hide older / flagged', fresh_72h: 'Recent (0-3d)', '7d':'Fresh ≤7d', ghost: 'Older / flagged only' };
  const sorts = { match: 'Local resume keywords', score: 'Listing priority' };
  const query = esc(f.q || 'All roles');
  const scope = esc([locations[f.loc], f.company, ages[f.freshness], f.one_per_company && '1 per company', sorts[f.sort]]
    .filter(Boolean).join(' · '));
  return `<li class="saved-search-row">
    <button type="button" class="pill-btn restore-search" data-restore="${i}">
      <span>Reopen ${query}</span><span class="saved-search-note">${scope}</span>
    </button>
    <button type="button" class="pill-btn" data-remove="${i}" aria-label="Remove ${query} · ${scope}">Remove</button>
  </li>`;
}

export function renderSavedSearches() {
  const el = document.getElementById('savedSearches');
  if (!el) return;
  const hadFocus = el.contains(document.activeElement);
  document.getElementById('savedSearchStatus').textContent = '';
  el.innerHTML = `
    <details class="saved-searches" ${S.savedSearches.length || S.savedSearchError ? 'open' : 'hidden'}>
      <summary>Saved searches (${S.savedSearches.length}) · This browser</summary>
      ${S.savedSearchError ? `<p class="saved-search-note saved-search-error" role="alert">${esc(S.savedSearchError)}</p><button class="pill-btn" data-command="retry-storage">Retry storage</button>` : ''}
      ${!S.savedSearchError && !S.savedSearches.length ? '<p class="saved-search-note">No saved searches yet. Choose your query and filters, then save this search.</p>' : ''}
      <ul class="saved-search-list">${S.savedSearches.map(savedSearchRow).join('')}</ul>
    </details>`;
  updateEmptySearchHint();
  if (hadFocus) (el.querySelector('button') || document.querySelector('.save-search'))?.focus();
}

export function saveCurrentSearch() {
  if (!loadSavedSearches()) { renderSavedSearches(); return; }
  const filters = searchFilters();
  if (hasSavedSearch(filters)) {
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
  Object.assign(S, item.filters, { filtersOpen: false });
  switchView('jobs');
  document.getElementById('savedSearchStatus').textContent = 'Search restored.';
  // Start keyboard navigation at the matches without opening a phone's text keyboard.
  document.getElementById('main').focus();
}

export function removeSavedSearch(index) {
  const id = S.savedSearches[index]?.id;
  if (!id || !loadSavedSearches()) { renderSavedSearches(); return; }
  const saved = persistSavedSearches(S.savedSearches.filter(item => item.id !== id));
  renderSavedSearches();
  if (saved) document.getElementById('savedSearchStatus').textContent = 'Saved search removed.';
}
