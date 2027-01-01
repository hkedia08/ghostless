import { ICON, S, esc, pingEvent } from './core.js';
import {
  alertLimit, discoveryCriteria, discoveryProblem, editDiscovery, hasDiscoveryFilters, hideKeys, renderDiscovery,
  searchAlertForm, searchAlertSupported
} from './discovery.js';
import { renderWorkspaceDock, renderWorkspaceHero } from './workspace.js';
import { invalidateScout, renderScoutForm, scoutAiDisclosure, stopSetup } from './career-scout.js';
import { renderMain, updateCsvLink } from './results.js';
import { renderSavedSearches } from './storage.js';
import { closeSearchAlert, updateResumeButton } from './resume-matcher.js';

export let debounceTimer = null;
export let pendingEdit = null;
let finishEdit;

const compactSearch = matchMedia('(max-width: 1199px)');
const tinySearch = matchMedia('(max-width: 374px), (min-width: 601px) and (max-width: 699px)');

function searchPlaceholder() {
  if (tinySearch.matches) return 'Job / URL';
  return compactSearch.matches ? 'Role, city or URL' : 'Role, company, city or job URL';
}

function syncSearchPlaceholder() {
  const field = document.querySelector('.search-form #searchInput');
  if (field) field.placeholder = searchPlaceholder();
}

compactSearch.addEventListener('change', syncSearchPlaceholder);
tinySearch.addEventListener('change', syncSearchPlaceholder);

export function renderHero() {
  const el = document.getElementById('heroStrip');
  const m = S.liveMetrics || {};
  const destination = {scout:'matches', companies:'jobs', workspace:'profile'}[S.view] || S.view;
  document.querySelectorAll('.topbar [data-view]').forEach(tab => {
    const current = tab.dataset.view === (tab.closest('.command-nav') ? destination : S.view);
    tab.classList.toggle('active', current);
    if (current) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  });
  if (S.view === 'workspace') {
    renderWorkspaceHero(el);
  } else if (S.view === 'scout') {
    el.innerHTML = `<div class="matches-intro"><button class="text-action" data-command="home">← Back to openings</button>
      <h1 class="hero-title">Career Scout</h1>
      <p class="hero-sub">Check up to 1,000 recently indexed roles. Your goal and criteria stay in this browser<span id="scoutAiDisclosure"></span>. Ranking uses keyword rules, not AI or a hiring prediction.</p></div>
      <div class="hero-kpis">
        <button class="pill-btn" id="matchesResume" data-command="resume" aria-haspopup="dialog" aria-controls="sheet">Match resume locally</button>
        ${S.resumeText ? '<button class="text-action" data-command="recommendations">Rank openings by resume →</button>' : ''}
      </div>`;
    scoutAiDisclosure();
  } else if (S.view === 'ghost-index') {
    el.innerHTML = `
      <div>
        <h1 class="hero-title">Public Ghost Index</h1>
        <p class="hero-sub">A closer look at company listing dates. Signals, not verdicts on active hiring.</p>
      </div>
      <div class="hero-kpis">
        <a class="pill-btn" href="/report">Read report ${ICON.ext}</a>
        <button class="text-action" data-command="report">${ICON.copy} Copy Shareable Ghost Report</button>
      </div>`;
  } else if (S.view === 'tracker') {
    el.innerHTML = `
      <div>
        <h1 class="hero-title">Your Private Tracker</h1>
        <p class="hero-sub">${S.mode === 'live_index'
          ? 'Only on this browser, even when signed in. Updating a status never submits an application or sends a message.'
          : 'Your saved, applied and hidden roles.'}</p>
        ${S.savedSearches.length ? '<button class="text-action" data-command="home">View saved searches in Openings</button>' : ''}
      </div>`;
  } else if (S.view === 'companies') {
    el.innerHTML = `
      <div>
        <h1 class="hero-title">Company search</h1>
        <p class="hero-sub">Find indexed listings and official careers pages.</p>
      </div>
      <a class="pill-btn" href="/companies">Company directory ${ICON.ext}</a>`;
  } else {
    const filtered = S.freshness === 'no_ghost';
    const count = filtered ? m.ghost_jobs : m.fresh_72h_jobs;
    const companies = m.companies_indexed ?? m.companies;
    const source = m.retained_jobs === 0 && Number.isFinite(m.companies_indexed) ? 'ATS feed' : 'employer';
    const status = S.mode === 'demo' ? 'Demo sandbox · illustrative listings'
      : !Number.isFinite(m.active_jobs) ? 'Direct from company career feeds'
      : `${m.active_jobs.toLocaleString()} indexed${Number.isFinite(companies) ? ` · ${companies.toLocaleString()} ${source}${companies === 1 ? '' : 's'}` : ''}
         ${Number.isFinite(count) ? `<span>${count.toLocaleString()} ${filtered ? 'older/flagged hidden' : 'fresh ≤3d'}</span>` : ''}`;
    el.innerHTML = `
      <div class="gl-firstlight">
        <h1 class="hero-title"><span>New job or</span> <span>just an update?</span></h1>
        <p class="hero-sub">${S.mode === 'demo' ? 'Compare sample listings' : 'Check listing dates'} without a login or resume.</p>
        <p class="index-context tnum" role="status"><span class="live-dot ${m.active_jobs && S.mode === 'live_index' ? 'online' : 'idle'}" aria-hidden="true"></span><span>${status}</span></p>
        ${m.example_jobs > 0 ? `<p class="listing-evidence" role="status">Index includes ${esc(m.example_jobs)} illustrative example(s), not confirmed openings. Examples have no application links and are included in these counts.</p>` : ''}
      </div>`;
  }
}

export function switchView(view) {
  const v = view === 'matches' ? 'scout' : view;
  const changed = S.view !== v;
  if (!changed && view === 'matches') return;
  const showSearches = S.view === 'tracker' && document.activeElement?.matches('[data-command="home"]');
  cancelPendingSearch();
  if (v !== 'scout') { invalidateScout(); stopSetup?.(); }
  S.view = v;
  S.page = 1;
  if (['/', '/ghost-index'].includes(location.pathname)) {
    const url = {'ghost-index':'/ghost-index', tracker:'/#tracker', matches:'/#matches'}[view] || '/';
    history.replaceState(null, '', url);
  }
  document.getElementById('toolbox').open = false;
  renderHero();
  renderDock();
  // Matches starts with simple criteria; the explicit Career Scout shortcut opens the goal editor.
  if (view === 'matches') document.querySelector('.scout-planner')?.removeAttribute('open');
  renderMain();
  if (changed) {
    window.scrollTo({top:0, behavior:'instant'});
    if (document.activeElement === document.body || document.activeElement.closest('#toolbox')) {
      document.querySelector('.command-nav [aria-current]')?.focus({preventScroll:true});
    }
  }
  if (showSearches) document.querySelector('#savedSearches .restore-search')?.focus();
}

export function cancelPendingSearch() {
  clearTimeout(debounceTimer);
  debounceTimer = null;
  finishEdit?.();
  pendingEdit = finishEdit = null;
}

export function debouncedRender() {
  clearTimeout(debounceTimer);
  pendingEdit ??= new Promise(resolve => { finishEdit = resolve; });
  debounceTimer = setTimeout(() => {
    cancelPendingSearch();
    S.page = 1;
    renderMain();
  }, 180);
}

export function validSearchLength(query) {
  return Array.from(query).length <= 160 && query.trim().split(/\s+/).length <= 10;
}

function syncSaveSearch() {
  const query = document.getElementById('searchInput').value;
  document.querySelector('.save-search').disabled = /^https?:\/\//i.test(query.trim()) ||
    !validSearchLength(query) || !!discoveryProblem();
}

export function updateFilterSummary() {
  const summary = document.getElementById('activeCriteria');
  if (!summary) return;
  const watch = document.getElementById('watchScout');
  if (watch) {
    watch.textContent = !hasDiscoveryFilters() && (S.q || S.company || S.loc) ? 'Watch in Career scout →' : 'Career scout →';
    watch.title = 'Start Scout with the keywords, company and location only.';
  }
  const problem = discoveryProblem();
  const panel = document.getElementById('filtersPanel');
  const previous = panel.querySelector('[aria-invalid]');
  previous?.removeAttribute('aria-invalid');
  previous?.removeAttribute('aria-errormessage');
  const error = document.getElementById('discoveryError');
  if (problem?.key) {
    const field = panel.querySelector(`[name="${problem.key}"]`);
    field.setAttribute('aria-invalid', 'true');
    field.setAttribute('aria-errormessage', error.id);
    field.closest('fieldset').append(error);
  }
  error.textContent = problem?.message || '';
  if (searchAlertForm) document.querySelector('.alert-toggle').title = searchAlertSupported() ? '' : alertLimit;
  syncSaveSearch();
  const filters = [];
  if (S.loc) filters.push(['loc', {india:'India', us:'US', europe:'Europe', remote:'Remote'}[S.loc]]);
  if (S.company) filters.push(['company', S.company]);
  if (S.freshness) filters.push(['freshness', {no_ghost:'Hide older / flagged', fresh_72h:'Recent (0-3d)', '7d':'Fresh ≤7d', ghost:'Older / flagged only'}[S.freshness]]);
  if (S.one_per_company) filters.push(['one_per_company', '1 per company']);
  if (S.sort !== 'freshest') filters.push(['sort', S.sort === 'match' ? 'Resume keywords' : 'Listing priority']);
  filters.push(...discoveryCriteria(S, problem?.key));
  summary.innerHTML = filters.map(([key, label]) =>
    `<button type="button" data-remove-filter="${key}" title="${esc(label)}"
      aria-label="Remove filter: ${key === 'one_per_company' ? 'company grouping' : esc(label)}"><span>${esc(label)}</span></button>`
  ).join(' · ') || 'All locations · All ages';
  const count = document.getElementById('filterCount');
  if (count) count.textContent = filters.length;
  document.querySelectorAll('[data-quick]').forEach(button => {
    const key = button.dataset.quick;
    const grouped = key === 'one_per_company';
    button.disabled = grouped && !!S.company;
    button.setAttribute('aria-pressed', grouped ? S.one_per_company : S[key] === button.dataset.value);
    if (grouped) button.title = S.company ? 'Showing all roles for this company' : 'Show one role per company';
  });
}

export function changeDiscoveryFilter(field) {
  closeSearchAlert({keepSkills: true});
  const reusePage = hideKeys.includes(field.name) && !pendingEdit;
  editDiscovery(field);
  if (field.name === 'salary_currency' && !S.salary_currency) return;
  if (field.name === 'indexed_after' && !field.checked) {
    renderDock();
    const updated = document.getElementById('indexedAfter');
    (updated.disabled ? document.querySelector('#filtersPanel > summary') : updated).focus({preventScroll: true});
  }
  if (field.type === 'text' && !discoveryProblem()) {
    updateFilterSummary();
    updateCsvLink();
    return debouncedRender();
  }
  cancelPendingSearch();
  if (!reusePage) S.page = 1;
  renderMain(undefined, {reusePage});
}

export function removeSearchFilter(button) {
  const key = button.dataset.removeFilter;
  const index = [...document.querySelectorAll('#activeCriteria button')].indexOf(button);
  const reusePage = (hideKeys.includes(key) || key === 'local') && !pendingEdit;
  cancelPendingSearch();
  if (key === 'salary') S.salary_min = S.salary_max = S.salary_currency = '';
  else if (key === 'local') hideKeys.forEach(name => { S[name] = false; });
  else if (hideKeys.includes(key) || key === 'one_per_company') S[key] = false;
  else S[key] = key === 'sort' ? 'freshest' : '';
  if (!reusePage) S.page = 1;
  renderDock();
  renderMain(undefined, {reusePage});
  const remaining = document.querySelectorAll('#activeCriteria button');
  const focus = index < 0 ? document.getElementById('main') :
    remaining[Math.min(index, remaining.length - 1)] || document.querySelector('#filtersPanel > summary');
  focus.focus({preventScroll: true});
}

export function showDiscoveryResults() {
  const panel = document.getElementById('filtersPanel');
  if (discoveryProblem()) {
    panel.open = true;
    (panel.querySelector('[aria-invalid]') || panel.querySelector('[data-command="reset"]')).focus();
    return;
  }
  panel.open = false;
  if (pendingEdit) {
    cancelPendingSearch();
    S.page = 1;
    renderMain();
  }
  document.getElementById('main').focus();
}

export function changeSearchFilter(key, value) {
  cancelPendingSearch();
  pingEvent('filter_search');
  S[key] = value;
  S.page = 1;
  renderDock();
  renderMain();
  document.querySelector(`[data-filter="${key}"][data-value="${value}"]`)?.focus({ preventScroll: true });
}

export function toggleQuickFilter(button) {
  const {quick:key, value} = button.dataset;
  const selected = S[key] === value;
  const scroller = button.parentElement;
  const left = scroller.scrollLeft;
  const next = key === 'one_per_company' ? !S.one_per_company : selected ? (key === 'freshness' ? 'no_ghost' : '') : value;
  changeSearchFilter(key, next);
  const updated = document.querySelector(`[data-quick="${key}"][data-value="${value}"]`);
  updated.parentElement.scrollLeft = left;
  updated.focus({preventScroll:true});
}

export const presets = `<div class="chip-group">
  <button class="chip" data-preset="remote">Remote engineer</button>
  <button class="chip" data-preset="us">US backend</button>
  <button class="chip" data-preset="fresh">Fresh ≤3d</button></div>`;

export function renderDock() {
  const dock = document.getElementById('dock');
  const sb = document.getElementById('subbar');
  document.getElementById('searchAlert').hidden = true;

  if (S.view === 'workspace') {
    renderWorkspaceDock(dock, sb);
  } else if (S.view === 'jobs') {
    const locs = [['','All'],['india','India'],['us','US'],['europe','Europe'],['remote','Remote']];
    const freshOpts = [
      ['no_ghost','Hide older / flagged','active-green'],
      ['fresh_72h','Recent (0-3d)','active-green'],
      ['7d','Fresh ≤7d','active-green'],
      ['','All Ages','active'],
      ['ghost','Older / flagged only','active-red'],
    ];
    dock.innerHTML = `
      <div class="filter-shell">
        <form class="search-form" role="search" method="post">
          <div class="search-box">
            <span class="ico">${ICON.search}</span>
            <input id="searchInput" name="url" class="search-input" aria-label="Search openings" aria-describedby="searchHelp urlCheckStatus" placeholder="${searchPlaceholder()}" value="${esc(S.q)}" autocomplete="off" />
            <span class="kbd" aria-hidden="true">/</span>
          </div>
          <button type="submit" class="pill-btn primary">Search</button>
        </form>
        <div class="utility-row">
          <button class="pill-btn" id="resumeBtn" aria-label="Match Resume (100% Local PDF)" data-command="resume">
            <svg class="resume-ico" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/></svg>
            <span id="resumeBtnTxt">Match Resume (100% Local PDF)</span><span class="compact">Match PDF</span>
          </button>
        </div>
        <div role="status" id="urlCheckStatus"></div>
        <div class="search-toolbar">
        <details class="filter-disclosure" id="filtersPanel" ${S.filtersOpen ? 'open' : ''}>
          <summary>${ICON.filter} Filters <span class="filter-count" id="filterCount">1</span>
            <svg width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="m2 4 4 4 4-4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </summary>
          <div class="filter-content">
          <div class="filter-row">
          <label class="field-label">Company
          <select id="companySelect" class="select" aria-label="Company filter">
            <option value="">All Companies (${S.companyOptions.length})</option>
            ${S.company && !S.companyOptions.some(c => c.name === S.company) ? `<option value="${esc(S.company)}" selected>${esc(S.company)} (saved filter)</option>` : ''}
            ${S.companyOptions.map(c => `<option value="${esc(c.name)}" ${S.company === c.name ? 'selected' : ''}>${esc(c.name)} (${c.jobs})</option>`).join('')}
          </select>
          </label>
          <label class="field-label">Sort by
          <select class="select" id="sortSelect" aria-label="Sort openings">
            <option value="freshest" ${S.sort==='freshest'?'selected':''}>Sort: Recent date first</option>
            <option value="match" ${S.sort==='match'?'selected':''}>Sort: Resume keywords (optional)</option>
            <option value="score" ${S.sort==='score'?'selected':''}>Sort: Listing priority</option>
          </select>
          </label>
        </div>
        <div>
          <p class="filter-legend">Location</p>
          <div class="chip-group" role="group" aria-label="Location filter">
            ${locs.map(([k,l]) => `<button class="chip ${S.loc===k?'active':''}" aria-pressed="${S.loc===k}" data-filter="loc" data-value="${k}">${l}</button>`).join('')}
          </div>
        </div>
        <div>
          <p class="filter-legend">Listing dates</p>
          <div class="chip-group" role="group" aria-label="Freshness filter">
            ${freshOpts.map(([k,l,cls]) => `<button class="chip ${S.freshness===k?cls:''}" aria-pressed="${S.freshness===k}" data-filter="freshness" data-value="${k}">${l}</button>`).join('')}
          </div>
        </div>
        ${renderDiscovery()}
        <div class="discovery-actions">
          ${presets}
          <button type="button" class="text-action" data-command="reset">Reset search</button>
          <button type="button" class="pill-btn primary" data-command="show-results">Show results</button>
        </div>
        <p class="saved-search-note" id="searchHelp">Every word must match; words can be in different fields. Listing priority is not personal fit.</p>
          </div>
        </details>
        <div class="quick-scroll" role="group" aria-label="Quick filters">
          <div class="quick-first">
            <button type="button" class="chip" data-quick="freshness" data-value="fresh_72h">Fresh ≤3d</button>
            <a class="chip" href="/internships" aria-label="Intern / New Grad"><span class="full-label">Intern / New Grad</span><span class="short-label">Interns</span></a>
          </div>
          <div class="quick-regions">
            ${locs.slice(1).map(([k,l]) => `<button type="button" class="chip" data-quick="loc" data-value="${k}">${l}</button>`).join('')}
            <button type="button" class="chip" data-quick="one_per_company" data-value="group">1 per company</button>
          </div>
        </div>
        <button type="button" class="pill-btn save-search" data-command="save-search" aria-controls="savedSearches"
          aria-description="Keep the query and filters in this browser. Use Save on a role to add it to Tracker."
          title="Save this search">${ICON.search}<span>Save this search</span></button>
        ${searchAlertForm ? '<button type="button" class="pill-btn alert-toggle" aria-label="Email alerts" aria-controls="searchAlert" aria-expanded="false">Alerts</button>' : ''}
        </div>
        <span class="saved-search-note" id="savedSearchStatus" role="status"></span>
        <section id="savedSearches" aria-label="Saved searches"></section>
      </div>`;
    dock.querySelector('.filter-shell').addEventListener('input', event => {
      document.getElementById('savedSearchStatus').textContent = '';
      if (event.target.id === 'searchInput') syncSaveSearch();
    });
    renderSavedSearches();
    updateResumeButton();
    sb.innerHTML = `
      <span id="resultMeta" class="tnum" role="status">Loading openings…</span>
      <span class="active-criteria" id="activeCriteria" role="group" aria-label="Active filters"></span>
      <span class="search-examples">Try <button class="text-action" data-command="try-city" aria-label="Try engineer Hyderabad">engineer Hyderabad ↗</button></span>
      ${S.mode === 'live_index' ? '<button class="text-action" id="watchScout" aria-label="Career scout" data-command="scout">Career scout →</button>' : ''}`;
    updateFilterSummary();
  } else if (S.view === 'scout') {
    renderScoutForm(dock);
    sb.innerHTML = '';
  } else if (S.view === 'ghost-index') {
    dock.innerHTML = `
      <div class="filter-shell">
        <div class="filter-row">
          <div class="search-box">
            <span class="ico">${ICON.search}</span>
            <input id="searchInput" class="search-input" aria-label="Filter Ghost Index companies" placeholder="Filter company or domain…" value="${esc(S.ghostQ)}" />
            <span class="kbd">/</span>
          </div>
          <select class="select" aria-label="Rank companies" id="ghostSortSelect">
            <option value="ghost_pct" ${S.ghostSort==='ghost_pct'?'selected':''}>Most flagged %</option>
            <option value="cleanest" ${S.ghostSort==='cleanest'?'selected':''}>Least flagged %</option>
            <option value="fresh_pct" ${S.ghostSort==='fresh_pct'?'selected':''}>Freshest ≤7d</option>
            <option value="total_open" ${S.ghostSort==='total_open'?'selected':''}>Most roles</option>
            <option value="median_days_open" ${S.ghostSort==='median_days_open'?'selected':''}>Oldest median</option>
          </select>
          <select class="select" aria-label="Minimum open roles" id="ghostMinJobsSelect">
            <option value="1" ${S.ghostMinJobs===1?'selected':''}>Min Roles: 1+</option>
            <option value="5" ${S.ghostMinJobs===5?'selected':''}>Min Roles: 5+</option>
            <option value="10" ${S.ghostMinJobs===10?'selected':''}>Min Roles: 10+</option>
            <option value="25" ${S.ghostMinJobs===25?'selected':''}>Min Roles: 25+</option>
          </select>
        </div>
      </div>`;
    sb.innerHTML = `<span id="resultMeta" class="tnum"></span><span class="privacy-note">Flag = age &gt;45d OR update ≥21d after ATS publish date; not proof of a ghost job</span>`;
  } else if (S.view === 'tracker') {
    if (S.mode === 'live_index') {
      dock.replaceChildren();
      sb.innerHTML = `<span id="resultMeta" role="status"></span><span class="privacy-note">${ICON.shield} Separate from Workspace</span>`;
      return;
    }
    const tabs = [['SAVED','Saved'],['APPLIED','Applied'],['SKIPPED','Hidden']];
    dock.innerHTML = `
      <div class="seg-nav" style="margin-bottom:12px">
        ${tabs.map(([k,l]) => `<button class="seg-tab ${S.trackerTab===k?'active':''}" aria-pressed="${S.trackerTab===k}" data-tracker-tab="${k}">${l}</button>`).join('')}
      </div>`;
    sb.innerHTML = '<span id="resultMeta"></span>';
  } else {
    dock.innerHTML = `
      <div class="filter-shell">
        <div class="filter-row">
          <div class="search-box">
            <span class="ico">${ICON.search}</span>
            <input id="searchInput" class="search-input" aria-label="Search companies" placeholder="Company or domain" value="${esc(S.compQ)}" />
            <span class="kbd">/</span>
          </div>
          <button class="chip ${S.compHasJobs?'active':''}" aria-pressed="${S.compHasJobs}" data-command="open-only">With indexed roles</button>
        </div>
      </div>`;
    sb.innerHTML = `<span id="resultMeta" class="tnum"></span><span class="privacy-note">Greenhouse · Ashby · Lever · SmartRecruiters · Workday</span>`;
  }
}
