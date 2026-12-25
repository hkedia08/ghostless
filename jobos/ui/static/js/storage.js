import { LS_KEYS, S, SKILL_LEXICON, esc, pingEvent, toast } from './core.js';
import { discoveryCriteria, discoveryParams, discoveryProblem, localHides, replaceDiscovery } from './discovery.js';
import { disclosedPay, isExampleJob, isExcerpt, listingLinks, workdayReference } from './feeds-metrics.js';
import { cancelPendingSearch, switchView } from './search-ui.js';
import { atsTime, observationTime, timestampLabel } from './timeline.js';
import { isTracked, posting, postingIndex } from './tracker-data.js';

/* ---- 100% Browser-Local Visitor Tracker ---- */
export let trackerReadError = '';
let trackedPostings = new Map();
const unreadable = 'Tracker could not be read. Existing browser data was not changed.';

function readLocalTracker() {
  const tracker = JSON.parse(localStorage.getItem(LS_KEYS.tracker) ?? '{}');
  if (!tracker || typeof tracker !== 'object' || Array.isArray(tracker) ||
      !Object.values(tracker).every(entry => entry && typeof entry === 'object' &&
        (isTracked(entry.status) || ['NEW', 'SKIPPED'].includes(entry.status)))) {
    throw new Error('Invalid tracker');
  }
  trackerReadError = '';
  return tracker;
}

export const lockHelp = 'Saving requires Web Locks. Use HTTPS or localhost in a supported browser. Search still works.';

export function withBrowserLock(key, write) {
  if (!navigator.locks) return Promise.reject(new Error('Browser storage lock unavailable'));
  return navigator.locks.request(key, write);
}

export function loadLocalTracker() {
  try {
    setTrackerSnapshot(readLocalTracker());
  } catch {
    trackerReadError = unreadable;
    toast(trackerReadError);
  }
}
export async function writeTracker(mutate) {
  try {
    return await withBrowserLock(LS_KEYS.tracker, () => {
      let tracker;
      try { tracker = readLocalTracker(); }
      catch {
        trackerReadError = unreadable;
        toast(trackerReadError);
        return null;
      }
      const next = mutate(tracker);
      if (next) localStorage.setItem(LS_KEYS.tracker, JSON.stringify(tracker));
      setTrackerSnapshot(tracker);
      return next || null;
    });
  } catch {
    toast(navigator.locks ? 'Tracker could not be saved. Previous roles and notes were kept. Retry in a browser with shared storage access.' : lockHelp);
    return null;
  }
}
export function updateLocalTracker(jobHash, mutate) {
  return writeTracker(tracker => {
    const next = mutate(tracker[jobHash], tracker);
    if (next) tracker[jobHash] = next;
    return next;
  });
}

function newerObservation(entry, job) {
  const saved = entry?.job;
  if (!saved || entry.chromeSave || !isTracked(entry.status) || saved.job_hash !== job.job_hash ||
      saved.company_name !== job.company_name || saved.ats_type !== job.ats_type) return false;
  const previous = atsTime(saved.last_seen_at);
  const seen = atsTime(job.last_seen_at);
  if (previous === null || seen === null || seen <= previous || seen !== atsTime(job.source_last_checked_at) ||
      job.source_fail_streak > 0 || !(job.source_health_ok === 1 || job.source_truncated === 1)) return false;
  const {href, reference, review} = listingLinks(job);
  return !review && !!href && (job.ats_type !== 'workday' || (!!reference && reference === workdayReference(saved)));
}

// A moved link or a verified row in a partial sample can refresh a save, but isn't a comparison baseline.
function sameListing(a, b) {
  return ['job_hash', 'company_name', 'ats_type', 'url', 'first_seen_at', 'title', 'location',
    'reappearance_count', 'lineage_repost_count'].every(key => a[key] === b[key]);
}

function disclosure(job) {
  const seen = observationTime(job.last_seen_at);
  const first = observationTime(job.first_seen_at, seen);
  if (S.mode !== 'live_index' || isExampleJob(job) || !job.job_hash || !job.company_name || !job.ats_type ||
      typeof job.url !== 'string' || !job.url.startsWith('https://') || job.source_health_ok !== 1 || job.source_fail_streak !== 0 ||
      job.source_truncated !== 0 || job.source_retained !== 0 || job.source_window_unknown ||
      seen === null || seen !== observationTime(job.source_last_checked_at) || first === null) return null;

  // scanner.py clips pay at 60 and normalized descriptions at 480. A final space can be stripped on save.
  // Only quote a self-contained, explicitly labelled requirement, never diff the preview.
  const pay = disclosedPay(job);
  const text = job.description_snippet;
  const requirement = ['ashby', 'lever'].includes(job.ats_type) && typeof text === 'string' && !isExcerpt(text, 479)
    ? text.trim().replace(/\s+/g, ' ').match(/(?:^|[.!?] )((?:minimum requirements|requirements|required qualifications|minimum qualifications): [^.!?:]{1,200}\.)$/i)?.[1]
    : '';
  return {first, seen, pay: pay && !isExcerpt(job.salary_text, 59) ? pay : '', requirement: requirement || ''};
}

function differences(before, after) {
  if (!before || !after || before.first !== after.first || !Number.isSafeInteger(before.seen) ||
      before.seen < after.first || before.seen >= after.seen) return [];
  const changes = [];
  const normalize = text => text.replace(/\s+/g, ' ').toLowerCase();
  const units = text => normalize(text).replace(/\d+(?:[.,]\d+)*/g, '#');
  if (typeof before.pay === 'string' && after.pay && units(before.pay) === units(after.pay) &&
      normalize(before.pay) !== normalize(after.pay)) changes.push(['Pay', before.pay, after.pay]);
  if (typeof before.requirement === 'string' && after.requirement &&
      normalize(before.requirement).split(':')[0] === normalize(after.requirement).split(':')[0] &&
      normalize(before.requirement) !== normalize(after.requirement)) {
    changes.push(['Requirements', before.requirement, after.requirement]);
  }
  return changes;
}

export function savedComparison(job) {
  const entry = S.tracker[job.job_hash];
  const saved = entry?.job;
  const before = saved?.previousDisclosure;
  if (!before || entry.chromeSave || !isTracked(entry.status) || !sameListing(saved, job) ||
      saved.last_seen_at !== job.last_seen_at || saved.salary_text !== job.salary_text ||
      saved.description_snippet !== job.description_snippet) return '';
  const after = disclosure(job);
  const changes = differences(before, after);
  if (!changes.length) return '';
  return `<details class="xray-details xray-comparison">
    <summary>${changes.map(([label]) => label).join(' &amp; ')} text differs</summary>
    <p>Two observations of this saved listing on this browser. Wording alone does not confirm a change in pay or eligibility.</p>
    <dl>${[before, after].map((snapshot, i) => `<dt>${timestampLabel(snapshot.seen)}</dt>
      <dd>${changes.map(change => esc(change[i + 1])).join('<br>')}</dd>`).join('')}</dl>
  </details>`;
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
      const before = sameListing(entry.job, job) ? disclosure(entry.job) : null;
      entry.job = before && differences(before, disclosure(job)).length ? {...job, previousDisclosure: before} : job;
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
function setTrackerSnapshot(tracker) {
  S.tracker = tracker;
  trackedPostings = postingIndex(tracker);
  const vals = Object.values(tracker);
  const cnt = vals.filter(v => isTracked(v.status)).length;
  const el = document.getElementById('cnt-tracker');
  if (el) el.textContent = cnt;
}

// Resolve local state only. The feed's ID and the imported, unverified copy stay separate.
export function trackerKey(job) {
  const hash = job.job_hash;
  const direct = S.tracker[hash];
  if (S.mode !== 'live_index' || (direct && direct.status !== 'NEW') || isExampleJob(job)) return hash;
  const key = posting(job.url)?.key;
  const linked = key && trackedPostings.get(key);
  return linked && linked.entry.status !== 'NEW' ? linked.hash : hash;
}

/* ---- Browser-local saved search criteria, never cached job results ---- */
export function searchFilters(source = S) {
  return {
    q: source.q.trim(), loc: source.loc, company: source.company,
    freshness: source.freshness, one_per_company: !source.company && source.one_per_company, sort: source.sort,
    ...discoveryParams(source),
  };
}

function savedCriteria(source = S) {
  return {...searchFilters(source), ...localHides(source)};
}

function validSearchCriteria(f) {
  return f && typeof f.q === 'string' && typeof f.company === 'string' &&
    ['', 'india', 'us', 'europe', 'remote'].includes(f.loc) &&
    ['', 'no_ghost', 'fresh_72h', '7d', 'ghost'].includes(f.freshness) &&
    ['freshest', 'match', 'score'].includes(f.sort) && !discoveryProblem(f);
}

function isOpeningsEntry(params) {
  return location.pathname === '/' && !location.hash.startsWith('#verify=') &&
    !['scout', 'resume', 'workspace', 'signin'].some(key => params.has(key));
}

function validEntry(f) {
  return validSearchCriteria(f) && [null, true, false].includes(f.groupingOverride) &&
    Array.from(f.q).length <= 160 && f.q.split(/\s+/).length <= 10 && f.company.length <= 160 &&
    ![f.exclude_companies, f.exclude_keywords, f.exclude_industries].some(value => /@|\d{6}/.test(value || '')) &&
    !/[@:/\\?=&\x00-\x1f\x7f]|\d{6}|\bwww\./i.test(`${f.q} ${f.company}`);
}

export function restoreOpeningsEntry(params) {
  if (!isOpeningsEntry(params)) return;
  const entry = history.state?.openings;
  if (!validEntry(entry)) return;
  const {q, company, loc, freshness, sort, groupingOverride} = entry;
  replaceDiscovery(entry);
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
  const openings = validEntry(filters) && knownQuery && knownCompany ? {
    q, company, loc, freshness, sort, groupingOverride, ...discoveryParams(filters), ...localHides(filters),
  } : null;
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
    S.savedSearches = data.items.map(item => ({ id: item.id, filters: savedCriteria(item.filters) }));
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
  hint.textContent = hasSavedSearch(savedCriteria())
    ? 'Reopen this saved search later to check for new matches.'
    : 'Choose Save this search to check again later. Saved roles go to Tracker.';
}

function savedSearchRow({filters: f}, i) {
  const locations = { '': 'All locations', india: 'India', us: 'US', europe: 'Europe', remote: 'Remote' };
  const ages = { '': 'All ages', no_ghost: 'Hide older / flagged', fresh_72h: 'Recent (0-3d)', '7d':'Fresh ≤7d', ghost: 'Older / flagged only' };
  const sorts = { match: 'Local resume keywords', score: 'Listing priority' };
  const query = esc(f.q || 'All roles');
  const scope = esc([locations[f.loc], f.company, ages[f.freshness], f.one_per_company && '1 per company', sorts[f.sort],
    ...discoveryCriteria(f).map(([, label]) => label)]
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
  const problem = discoveryProblem();
  if (problem) return toast(problem.message);
  if (!loadSavedSearches()) { renderSavedSearches(); return; }
  const filters = savedCriteria();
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
  replaceDiscovery();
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
