import {
  applyResumeFromDrawer, clearResume, closeSheet, copyText, handleResumeFile,
  openJobDetail, openPrep, openResumeDrawer
} from './drawers.js';
import { LS_KEYS, S, pingEvent, publicBase, toast } from './core.js';
import {
  cancelPendingSearch, changeSearchFilter, debouncedRender, renderDock, renderHero,
  switchView, toggleQuickFilter
} from './search-ui.js';
import { renderMain } from './results.js';
import { accountButton, initAccount, wsAction, wsSubmit } from './workspace.js';
import { copyRssFeed, loadCompanyOptions, loadLiveMetrics } from './feeds-metrics.js';
import {
  broadenSearch, copyShareableGhostReport, filterByCompany, markJobStatus,
  resetFilters, retryLiveJobs, tryCitySearch
} from './job-actions.js';
import {
  loadLocalTracker, loadSavedSearches, removeSavedSearch, renderSavedSearches,
  restoreOpeningsEntry, restoreSavedSearch, saveCurrentSearch
} from './storage.js';
import { copyScoutFeed, openScoutFromSearch, scoutRun } from './career-scout.js';
import { closeSearchAlert, setResumeText, showSearchAlert } from './resume-matcher.js';
import { activateRow, navigateRows } from './inspector.js';

document.addEventListener('keydown', e => {
  const sheet = document.getElementById('sheet');
  if (sheet.classList.contains('open')) {
    if (e.key === 'Escape') { e.preventDefault(); closeSheet(); }
    if (e.key === 'Tab') {
      const controls = [...sheet.querySelectorAll('button, a[href], input, textarea, select, summary, [tabindex="0"]')]
        .filter(el => !el.disabled && el.getClientRects().length);
      const first = controls[0], last = controls[controls.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === sheet)) {
        e.preventDefault(); last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault(); first.focus();
      }
    }
    return;
  }
  if (e.key === 'Escape') {
    document.querySelectorAll('.toolbox[open], .job-more[open]').forEach(el => {
      el.open = false;
      el.querySelector('summary').focus();
    });
  }
  if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey ||
      e.target.isContentEditable || e.target.closest('input, textarea, select')) return;
  if (e.key === '/') {
    e.preventDefault();
    const inp = document.getElementById('searchInput');
    if (inp) inp.focus();
  } else navigateRows(e);
});

document.addEventListener('click', e => {
  document.querySelectorAll('.toolbox[open], .job-more[open]').forEach(el => {
    if (!el.contains(e.target)) el.open = false;
  });
});

document.getElementById('backdrop').addEventListener('click', closeSheet);
document.addEventListener('toggle', event => {
  if (event.target.id === 'filtersPanel') S.filtersOpen = event.target.open;
}, true);
document.addEventListener('input', event => {
  if (event.target.id !== 'searchInput') return;
  if (S.view === 'jobs') {
    closeSearchAlert({keepSkills: true});
    const field = event.target;
    const check = /^https?:\/\//i.test(field.value.trim());
    const button = field.form.querySelector('button[type=submit]');
    field.form.classList.toggle('check-form', check);
    document.getElementById('urlCheckStatus').replaceChildren();
    button.textContent = check ? 'Check age' : 'Search';
    button.disabled = false;
    if (check) {
      // Never copy a pasted posting URL to search, RSS, alerts or saved criteria.
      cancelPendingSearch();
      if (event.inputType === 'insertFromPaste') field.form.requestSubmit();
      return;
    }
    S.q = field.value;
  } else if (S.view === 'ghost-index') S.ghostQ = event.target.value;
  else if (S.view === 'companies') S.compQ = event.target.value;
  debouncedRender();
});
document.addEventListener('change', event => {
  const field = event.target;
  switch (field.id) {
    case 'resumeFileInput': return handleResumeFile(field.files[0]);
    case 'companySelect': closeSearchAlert({keepSkills: true}); S.company = field.value; break;
    case 'sortSelect': S.sort = field.value; break;
    case 'ghostSortSelect': S.ghostSort = field.value; break;
    case 'ghostMinJobsSelect': S.ghostMinJobs = Number(field.value); break;
    default: return;
  }
  cancelPendingSearch();
  S.page = 1;
  renderMain();
});
document.addEventListener('auxclick', event => {
  if (event.button === 1 && !event.defaultPrevented && event.target.closest('a[href][data-event=apply]')) pingEvent('apply');
});
document.addEventListener('click', event => {
  if (activateRow(event.target)) return;
  const tab = event.target.closest('.command-nav a[data-view]');
  if (tab && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    return switchView(tab.dataset.view);
  }
  const link = event.target.closest('a[data-event]');
  if (link) pingEvent(link.dataset.event);
  const button = event.target.closest('button');
  if (button && !button.disabled) {
    const d = button.dataset;
    if (d.view) return switchView(d.view);
    if (d.page) {
      S.page += Number(d.page);
      renderMain();
      if (S.view === 'jobs') window.scrollTo({top:0,behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'});
      return;
    }
    switch (d.command) {
      case 'home': return switchView('jobs');
      case 'workspace': return switchView('workspace');
      case 'account': return accountButton();
      case 'close': return closeSheet();
      case 'rss': return copyRssFeed();
      case 'report': return copyShareableGhostReport();
      case 'resume': return openResumeDrawer(button);
      case 'choose-file': return document.getElementById('resumeFileInput').click();
      case 'clear-resume': return clearResume();
      case 'apply-resume': return applyResumeFromDrawer();
      case 'try-city': return tryCitySearch();
      case 'save-search': return saveCurrentSearch();
      case 'retry-storage': loadSavedSearches(); return renderSavedSearches();
      case 'retry-dock': return renderDock();
      case 'retry': return renderMain();
      case 'retry-live': return retryLiveJobs();
      case 'scout': return openScoutFromSearch();
      case 'scout-feed': return copyScoutFeed();
      case 'changes': scoutRun.onlyChanged = !scoutRun.onlyChanged; return renderMain();
      case 'more-matches': scoutRun.limit += 20; return renderMain();
      case 'prepare': return openPrep(button.closest('article').dataset.job);
      case 'broaden': return broadenSearch();
      case 'reset': return resetFilters();
      case 'clear-query': S.q = ''; S.page = 1; renderDock(); return renderMain();
      case 'open-only': S.compHasJobs = !S.compHasJobs; S.page = 1; renderDock(); return renderMain();
    }
    if (button.matches('.alert-toggle')) {
      return document.getElementById('searchAlert').hidden ? showSearchAlert() : closeSearchAlert();
    }
    if (d.skillsAlert !== undefined || d.searchAlert !== undefined) return showSearchAlert(d.skillsAlert !== undefined);
    if (d.gap) {
      pingEvent('copy_summary');
      return copyText(`${d.gap} · Keyword overlap only. ${publicBase}`, 'Skill-gap snapshot copied');
    }
    const job = button.closest('article[data-job]')?.dataset.job;
    if (d.detail !== undefined && job) return openJobDetail(job, button);
    if (d.setStatus && job) return markJobStatus(job, d.setStatus);
    if (d.dm) return copyText(d.dm, 'Referral DM copied');
    if (d.company) {
      if (d.fresh) Object.assign(S, {q:'', loc:'', freshness:d.fresh, groupingOverride:null});
      return filterByCompany(d.company);
    }
    if (d.quick) return toggleQuickFilter(button);
    if (d.filter) return changeSearchFilter(d.filter, d.value);
    if (d.restore !== undefined) return restoreSavedSearch(Number(d.restore));
    if (d.remove !== undefined) return removeSavedSearch(Number(d.remove));
    if (d.trackerTab) { S.trackerTab = d.trackerTab; renderDock(); return renderMain(); }
    if (d.preset) {
      Object.assign(S, {q: {remote:'engineer', us:'backend', fresh:''}[d.preset], company:'', loc:'', freshness:'no_ghost'});
      return d.preset === 'fresh' ? changeSearchFilter('freshness', 'fresh_72h') : changeSearchFilter('loc', d.preset);
    }
  }
  const el = event.target.closest('[data-ws]');
  if (el && !el.disabled) wsAction(el, event);
});
document.addEventListener('submit', event => {
  if (event.target.matches('.search-form:not(.check-form)')) {
    event.preventDefault();
    cancelPendingSearch();
    pingEvent('filter_search');
    S.page = 1;
    return renderMain();
  }
  const form = event.target.closest('form[data-wsform]');
  if (!form) return;
  event.preventDefault();
  wsSubmit(form);
});

(async () => {
  const params = new URLSearchParams(location.search);
  S.company = (params.get('company') || '').slice(0, 160);
  const initialQuery = params.get('q') || '';
  S.q = /^https?:\/\//i.test(initialQuery.trim()) ? '' : initialQuery.slice(0, 160);
  if (['india','us','europe','remote'].includes(params.get('loc'))) S.loc = params.get('loc');
  if (['no_ghost','fresh_72h','7d','ghost',''].includes(params.get('freshness'))) S.freshness = params.get('freshness');
  if (S.loc && params.get('one_per_company') === 'false') S.groupingOverride = false;
  restoreOpeningsEntry(params);
  loadLocalTracker();
  loadSavedSearches();
  document.querySelectorAll('[data-view]').forEach(b => {
    b.classList.toggle('active', b.dataset.view === S.view);
    if (b.dataset.view === S.view) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
  try {
    const savedResume = localStorage.getItem(LS_KEYS.resume);
    if (savedResume) setResumeText(savedResume, { persist: false, silent: true });
  } catch { toast('Stored resume could not be loaded from this browser.'); }
  renderHero();
  renderDock();
  if (params.get('resume') === '1' && S.view === 'jobs') openResumeDrawer();
  if (params.get('scout') === '1' && S.view === 'jobs') openScoutFromSearch();
  await Promise.all([
    renderMain(),
    loadLiveMetrics().catch(() => {
      document.getElementById('liveNote').textContent = 'Index status unavailable';
      toast('Index status is unavailable. Openings load independently.');
    }),
    loadCompanyOptions(),
    initAccount(),
  ]);
})();
