import { S, esc } from './core.js';
import { activityWarning, previousVisit, validCutoff, viewLimit } from './discovery-history.js';

const experienceBands = ['0-2', '2-4', '4-6', '6+'];
const currencies = ['INR', 'USD', 'EUR', 'GBP'];
const exclusions = {exclude_companies: 'companies', exclude_keywords: 'keywords', exclude_industries: 'industries'};
const publicKeys = ['experience', 'salary_min', 'salary_max', 'salary_currency', ...Object.keys(exclusions), 'indexed_after'];
const hides = {hideViewed: 'viewed', hideSaved: 'saved', hideApplied: 'applied'};
export const hideKeys = Object.keys(hides);
let linkProblem = '';

// Only this allowlist goes to the public jobs, CSV and RSS endpoints.
export function discoveryParams(f = S) {
  const params = {};
  for (const key of publicKeys) {
    if (!f[key]) continue;
    if (key === 'salary_currency' && !f.salary_min && !f.salary_max) continue;
    params[key] = Object.hasOwn(exclusions, key) ? f[key].split(',').map(item => item.trim()).join(',') : f[key];
  }
  return params;
}

export function localHides(f = S) {
  return Object.fromEntries(hideKeys.filter(key => f[key]).map(key => [key, true]));
}

export function hasDiscoveryFilters() {
  return !!linkProblem || publicKeys.some(key => S[key]) || hideKeys.some(key => S[key]);
}

export const searchAlertForm = document.querySelector('#searchAlert form');
export const alertLimit = 'Email alerts only support keywords, company and location for new ≤72h roles. Save this search to keep all filters.';

export function searchAlertSupported() {
  return !!searchAlertForm && !hasDiscoveryFilters() && S.freshness !== 'ghost';
}

export function replaceDiscovery(f = {}) {
  linkProblem = '';
  for (const key of publicKeys) S[key] = f[key] ?? '';
  for (const key of hideKeys) S[key] = f[key] === true;
}

export function discoveryProblem(f = S) {
  if (f === S && linkProblem) return {message: linkProblem};
  if (publicKeys.some(key => key in f && typeof f[key] !== 'string') ||
      hideKeys.some(key => key in f && typeof f[key] !== 'boolean')) {
    return {message: 'Invalid discovery filters.'};
  }
  if (f.experience && !experienceBands.includes(f.experience)) {
    return {key: 'experience', message: 'Choose one of the listed minimum experience ranges.'};
  }
  if (f.indexed_after && !validCutoff(f.indexed_after)) {
    return {key: 'indexed_after', message: 'The indexing cutoff must be a valid UTC time, not in the future.'};
  }
  for (const key of ['salary_min', 'salary_max']) {
    if (f[key] && (!/^\d{1,16}$/.test(f[key]) || !Number.isSafeInteger(Number(f[key])))) {
      return {key, message: 'Enter annual pay in whole units, using digits only.'};
    }
  }
  if (f.salary_min || f.salary_max) {
    if (!currencies.includes(f.salary_currency)) {
      return {key: 'salary_currency', message: 'Choose INR, USD, EUR or GBP for the salary range.'};
    }
    if (f.salary_min && f.salary_max && Number(f.salary_min) > Number(f.salary_max)) {
      return {key: 'salary_max', message: 'Maximum salary must be at least the minimum.'};
    }
  } else if (f.salary_currency) {
    return {key: 'salary_min', message: 'Choose a minimum or maximum salary with the currency.'};
  }
  for (const [key, label] of Object.entries(exclusions)) {
    if (!f[key]) continue;
    const items = f[key].split(',').map(item => item.trim());
    if ([...f[key]].length > 400 || items.length > 10 || items.some(item => !item || [...item].length > 80)) {
      return {key, message: `Excluded ${label}: use 1-10 nonempty items, up to 80 characters each and 400 in total.`};
    }
    if (/[\u0000-\u001f\u007f]|:\/\/|\bwww\.|\S+@\S+/i.test(f[key])) {
      return {key, message: `Excluded ${label}: use plain terms, not URLs or email addresses.`};
    }
  }
  return null;
}

export function readDiscoveryLink(params) {
  const filters = {};
  for (const key of publicKeys) {
    if (!params.has(key)) continue;
    if (params.getAll(key).length !== 1) {
      linkProblem = 'A filter appears more than once in this link. Reset filters to start again.';
      return;
    }
    filters[key] = params.get(key);
  }
  const problem = discoveryProblem(filters);
  if (problem) linkProblem = `${problem.message} Reset the filters to clear this link's criteria.`;
  else replaceDiscovery(filters);
}

export function editDiscovery(field) {
  const key = field.name;
  if (hideKeys.includes(key)) S[key] = field.checked;
  else if (key === 'indexed_after') S.indexed_after = field.checked ? field.value : '';
  else if (key.startsWith('salary_')) {
    S.salary_min = document.getElementById('salaryMin').value.trim();
    S.salary_max = document.getElementById('salaryMax').value.trim();
    S.salary_currency = S.salary_min || S.salary_max ? document.getElementById('salaryCurrency').value : '';
  } else if (publicKeys.includes(key)) S[key] = field.value.trim();
}

function utcLabel(value) {
  return `${value.slice(0, 10)} ${value.slice(11, 19)} UTC`;
}

export function discoveryCriteria(f = S, invalidKey = '') {
  const criteria = [];
  if (f.experience) criteria.push(['experience', `${f.experience} years minimum`]);
  if (invalidKey.startsWith('salary_')) criteria.push(['salary', 'Check salary']);
  else if (f.salary_min || f.salary_max) {
    const amount = value => Number(value).toLocaleString(f.salary_currency === 'INR' ? 'en-IN' : 'en-US');
    const range = f.salary_min && f.salary_max ? `${amount(f.salary_min)}–${amount(f.salary_max)}`
      : f.salary_min ? `from ${amount(f.salary_min)}` : `up to ${amount(f.salary_max)}`;
    criteria.push(['salary', `${f.salary_currency} ${range}/yr`]);
  }
  for (const [key, label] of Object.entries(exclusions)) {
    if (f[key]) criteria.push([key, key === invalidKey ? `Check excluded ${label}` : `Exclude ${label}: ${f[key]}`]);
  }
  if (f.indexed_after) criteria.push(['indexed_after', `Indexed after ${utcLabel(f.indexed_after)}`]);
  for (const key of hideKeys) {
    if (f[key]) criteria.push([key, `Hide ${hides[key]}`]);
  }
  return criteria;
}

export function strictFilterHelp() {
  const notes = [], actions = [];
  if (S.salary_min || S.salary_max) {
    notes.push(`Many listings omit pay. Only disclosed annual pay in ${esc(S.salary_currency)} can match.`);
    actions.push('<button class="pill-btn" data-remove-filter="salary">Remove salary filter</button>');
  }
  if (S.experience) {
    notes.push('Roles with no stated minimum experience are excluded.');
    actions.push('<button class="pill-btn" data-remove-filter="experience">Any experience</button>');
  }
  if (S.indexed_after) {
    notes.push('The cutoff uses when Ghostless first saw each listing, not when the employer posted it.');
    actions.push('<button class="pill-btn" data-remove-filter="indexed_after">Any indexing date</button>');
  }
  return notes.length ? `<p>${notes.join(' ')}</p><div class="discovery-recovery">${actions.join('')}</div>` : '';
}

export function renderDiscovery() {
  const previous = previousVisit();
  const cutoff = S.indexed_after || previous;
  const currency = S.salary_currency || 'INR';
  return `<div id="discoveryFields">
    <fieldset>
      <legend>Minimum experience</legend>
      <select class="select" id="experience" name="experience" aria-label="Minimum experience" aria-describedby="experienceHelp">
        <option value="">Any experience</option>
        ${experienceBands.map(band => `<option value="${band}" ${S.experience === band ? 'selected' : ''}>${band} years</option>`).join('')}
      </select>
      <p id="experienceHelp">2, 4 and 6 years start the next range. Selecting a range excludes roles with no stated minimum.</p>
    </fieldset>
    <fieldset>
      <legend>Disclosed annual salary</legend>
      <div class="discovery-inputs">
        <label>Currency<select class="select" id="salaryCurrency" name="salary_currency" aria-describedby="salaryHelp">
          ${currencies.map(code => `<option ${currency === code ? 'selected' : ''}>${code}</option>`).join('')}
        </select></label>
        <label>Minimum<input type="text" inputmode="numeric" id="salaryMin" name="salary_min" aria-label="Minimum annual salary"
          aria-describedby="salaryHelp" autocomplete="off" value="${esc(S.salary_min)}"></label>
        <label>Maximum<input type="text" inputmode="numeric" id="salaryMax" name="salary_max" aria-label="Maximum annual salary"
          aria-describedby="salaryHelp" autocomplete="off" value="${esc(S.salary_max)}"></label>
      </div>
      <p id="salaryHelp">Enter one or both amounts in whole units (INR 1500000 = 15 lakh). No conversions. Missing or unclear pay is excluded when filtered.</p>
    </fieldset>
    <fieldset class="discovery-wide">
      <legend>Exclude from results</legend>
      <div class="discovery-inputs">
        ${Object.entries(exclusions).map(([key, label]) => `<label>Exclude ${label}
          <input type="text" id="${key}" name="${key}" aria-describedby="excludeHelp" autocomplete="off" value="${esc(S[key])}"></label>`).join('')}
      </div>
      <p id="excludeHelp">Separate literal terms with commas. Case does not matter. Up to 10 per field, 80 characters each, 400 total.</p>
    </fieldset>
    <fieldset>
      <legend>First indexed by Ghostless</legend>
      <label class="discovery-check"><input type="checkbox" name="indexed_after" id="indexedAfter" aria-describedby="indexHelp"
        value="${esc(cutoff)}" ${S.indexed_after ? 'checked' : ''} ${cutoff ? '' : 'disabled'}>
        ${cutoff && cutoff !== previous ? 'Use saved indexing cutoff' : 'Newly indexed since last visit'}</label>
      <p id="indexHelp">${cutoff ? `After <time datetime="${esc(cutoff)}">${esc(utcLabel(cutoff))}</time>.` : 'Available on your next visit.'}
        First seen here, not necessarily newly posted. Saving a search keeps this cutoff.</p>
    </fieldset>
    <fieldset id="localHides" ${S.mode === 'live_index' ? '' : 'hidden'}>
      <legend>On this browser</legend>
      <div class="discovery-checks">
        ${hideKeys.map(key => `<label class="discovery-check"><input type="checkbox" id="${key}" name="${key}"
          aria-describedby="hideHelp" ${S[key] ? 'checked' : ''}>Hide ${hides[key]}</label>`).join('')}
      </div>
      <p id="hideHelp">Uses this browser's Tracker and the last ${viewLimit} roles you open. New views are hidden on the next refresh. CSV and RSS use public filters only.</p>
    </fieldset>
    <p id="activityWarning" class="discovery-wide" role="status">${esc(activityWarning())}</p>
    <p id="discoveryError" class="discovery-wide" role="alert"></p>
  </div>`;
}
