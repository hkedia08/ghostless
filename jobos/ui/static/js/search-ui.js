import { ICON, S, esc, pingEvent } from './core.js';
import { renderWorkspaceDock, renderWorkspaceHero } from './workspace.js';
import { invalidateScout, renderScoutForm, scoutAiDisclosure, stopSetup } from './career-scout.js';
import { renderMain } from './results.js';
import { renderSavedSearches } from './storage.js';
import { updateResumeButton } from './resume-matcher.js';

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
  if (S.view === 'workspace') {
    renderWorkspaceHero(el);
  } else if (S.view === 'scout') {
    el.innerHTML = `<div><button class="text-action" data-command="home">← Back to openings</button>
      <h1 class="hero-title">Career scout</h1>
      <p class="hero-sub">Check up to 1,000 recently indexed roles. Your goal and criteria stay in this browser<span id="scoutAiDisclosure"></span>. Ranking uses keyword rules, not AI or a hiring prediction.</p></div>`;
    scoutAiDisclosure();
  } else if (S.view === 'ghost-index') {
    el.innerHTML = `
      <div>
        <h1 class="hero-title">Public Ghost Index</h1>
        <p class="hero-sub">A closer look at company listing dates. Signals, not verdicts on active hiring.</p>
      </div>
      <div class="hero-kpis">
        <button class="pill-btn primary" data-command="report">${ICON.copy} Copy Shareable Ghost Report</button>
      </div>`;
  } else if (S.view === 'tracker') {
    el.innerHTML = `
      <div>
        <h1 class="hero-title">Your Private Tracker</h1>
        <p class="hero-sub">Your next steps, all in one place. Roles and notes stay on this browser.</p>
        ${S.savedSearches.length ? '<button class="text-action" data-command="home">View saved searches in Openings</button>' : ''}
      </div>`;
  } else if (S.view === 'companies') {
    el.innerHTML = `
      <div>
        <h1 class="hero-title">Direct ATS Directory</h1>
        <p class="hero-sub">Explore employers with public career feeds. Go straight to their openings.</p>
      </div>`;
  } else {
    el.innerHTML = `
      <div class="gl-firstlight">
        <h1 class="hero-title"><span>New job or</span> <span>just an update?</span></h1>
        <p class="hero-sub">${S.mode === 'demo' ? 'Explore sample openings and compare listing dates' : '<span class="hero-long">Compare the dates employers publish across five ATS platforms</span><span class="hero-short">Compare official employer dates</span>'}, without a login or resume.</p>
        ${(m.example_jobs || 0) > 0 ? `<p class="listing-evidence" role="status">Index includes ${m.example_jobs} illustrative example(s), not confirmed openings. Examples have no application links and are included in these counts.</p>` : ''}
        <p class="index-context tnum" role="status"><span class="live-dot ${m.active_jobs && S.mode === 'live_index' ? 'online' : 'idle'}" aria-hidden="true"></span>${S.mode === 'demo' ? 'Demo sandbox · illustrative listings' : Number.isFinite(m.active_jobs) ? `${m.active_jobs.toLocaleString()} indexed · ${m.companies_indexed ?? m.companies ?? 0} ATS feeds · ${S.freshness === 'no_ghost' ? `${(m.ghost_jobs ?? 0).toLocaleString()} older/flagged hidden` : `${(m.fresh_72h_jobs ?? 0).toLocaleString()} fresh ≤3d`}` : 'Direct from company career feeds'}</p>
      </div>`;
  }
}

export function switchView(v) {
  const showSearches = S.view === 'tracker' && document.activeElement?.matches('[data-command="home"]');
  cancelPendingSearch();
  if (v !== 'scout') { invalidateScout(); stopSetup?.(); }
  S.view = v;
  S.page = 1;
  if (['/', '/ghost-index'].includes(location.pathname)) {
    history.replaceState(null, '', v === 'ghost-index' ? '/ghost-index' : v === 'tracker' ? '/#tracker' : '/');
  }
  document.querySelectorAll('[data-view]').forEach(b => {
    b.classList.toggle('active', b.dataset.view === v);
    if (b.dataset.view === v) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
  const current = document.querySelector('.command-nav [aria-current]');
  if (current) current.parentElement.scrollLeft = current.offsetLeft - current.parentElement.clientWidth / 2 + current.offsetWidth / 2;
  document.getElementById('toolbox').open = false;
  renderHero();
  renderDock();
  renderMain();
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

export function updateFilterSummary() {
  const watch = document.getElementById('watchScout');
  if (watch) watch.textContent = S.q || S.company || S.loc ? 'Watch in Career scout →' : 'Career scout →';
  const filters = [];
  if (S.loc) filters.push({india:'India', us:'US', europe:'Europe', remote:'Remote'}[S.loc]);
  if (S.company) filters.push(S.company);
  if (S.freshness) filters.push({no_ghost:'Hide older / flagged', fresh_72h:'Recent (0-3d)', '7d':'Fresh ≤7d', ghost:'Older / flagged only'}[S.freshness]);
  if (S.one_per_company) filters.push('1 per company');
  if (S.sort !== 'freshest') filters.push(S.sort === 'match' ? 'Resume keywords' : 'Listing priority');
  const summary = document.getElementById('activeCriteria');
  if (summary) summary.textContent = filters.length ? filters.join(' · ') : 'All locations · All ages';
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
        ${presets}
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
        <button type="button" class="pill-btn alert-toggle" aria-label="Email alerts" aria-controls="searchAlert" aria-expanded="false">Alerts</button>
        </div>
        <span class="saved-search-note" id="savedSearchStatus" role="status"></span>
        <section id="savedSearches" aria-label="Saved searches"></section>
      </div>`;
    const query = document.getElementById('searchInput');
    const save = dock.querySelector('.save-search');
    function syncSaveSearch() {
      document.getElementById('savedSearchStatus').textContent = '';
      save.disabled = /^https?:\/\//i.test(query.value.trim()) || !validSearchLength(query.value);
    }
    dock.querySelector('.filter-shell').addEventListener('input', syncSaveSearch);
    syncSaveSearch();
    renderSavedSearches();
    updateResumeButton();
    sb.innerHTML = `
      <span id="resultMeta" class="tnum" role="status">Loading openings…</span>
      <span class="active-criteria" id="activeCriteria"></span>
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
    const tabs = [['SAVED','Saved'],['APPLIED','Applied'],['SKIPPED','Hidden']];
    dock.innerHTML = `
      <div class="seg-nav" style="margin-bottom:12px">
        ${tabs.map(([k,l]) => `<button class="seg-tab ${S.trackerTab===k?'active':''}" aria-pressed="${S.trackerTab===k}" data-tracker-tab="${k}">${l}</button>`).join('')}
      </div>`;
    sb.innerHTML = `<span id="resultMeta"></span><span class="privacy-note">${ICON.shield} Stored only in your browser localStorage</span>`;
  } else {
    dock.innerHTML = `
      <div class="filter-shell">
        <div class="filter-row">
          <div class="search-box">
            <span class="ico">${ICON.search}</span>
            <input id="searchInput" class="search-input" aria-label="Search companies" placeholder="Company or domain" value="${esc(S.compQ)}" />
            <span class="kbd">/</span>
          </div>
          <button class="chip ${S.compHasJobs?'active':''}" aria-pressed="${S.compHasJobs}" data-command="open-only">With Open Roles</button>
        </div>
      </div>`;
    sb.innerHTML = `<span id="resultMeta" class="tnum"></span><span class="privacy-note">Greenhouse · Ashby · Lever · SmartRecruiters · Workday</span>`;
  }
}
