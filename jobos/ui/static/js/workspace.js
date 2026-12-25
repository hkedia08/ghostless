import { ICON, S, esc, pingEvent, safeUrl, toast } from './core.js';
import { closeSheet, openSheet } from './drawers.js';
import { renderDock, renderHero, switchView } from './search-ui.js';
import { renderMain, renderRequest } from './results.js';
import { SCOUT_KEY, planFields, scoutRun } from './career-scout.js';

/* ---- Optional account workspace ----
   Shown only when the server reports sign-in is configured. Guest data in this browser
   (resume, tracker, notes, referral drafts, saved searches) is never uploaded or copied:
   only what the user explicitly saves while signed in goes to their account. */
export const W = {
  enabled: false, authed: false, csrf: '', profile: null, counts: {scouts: 0, tracked: 0, unread: 0}, limits: {},
  billing: null, emailAvailable: false, emailAllowed: false, outcomeInsights: false,
  tab: 'inbox', inbox: null, scouts: null, tracked: null, statuses: [], trackFilter: 'ALL',
  matches: {}, editing: null, conflicts: {}, lastSync: 0, lastPoll: 0, busy: false,
};
const WS_TABS = [['inbox', 'Inbox'], ['scouts', 'Scouts'], ['tracked', 'Tracked'], ['profile', 'Profile & data']];
const TRACK_LABELS = {SAVED: 'Saved', APPLYING: 'Preparing', APPLIED: 'Applied', INTERVIEWING: 'Interviewing', OFFER: 'Offer', CLOSED: 'Closed'};
const FRESH_LABELS = {no_ghost: 'Hide older / flagged', fresh_72h: 'Recent (0–3 days)', active: 'Recent & active', all: 'All ages'};
const DELETE_PHRASE = 'delete my ghostless data';
const SIGNIN_MESSAGES = {
  ok: 'Signed in. Your workspace is synced on this device.',
  cancelled: 'Sign-in was cancelled. You can keep using Ghostless as a guest.',
  failed: 'Sign-in could not be completed. Please try again.',
  expired: 'That sign-in attempt expired. Please start again.',
  unavailable: 'Sign-in is temporarily unavailable. Guest features still work.',
  busy: 'Sign-in is busy right now. Please try again in a minute.',
};
const fmtWhen = iso => {
  const t = Date.parse(iso);
  return Number.isFinite(t) ? new Date(t).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'}) : 'unknown time';
};

async function wsApi(path, {method = 'GET', body} = {}) {
  const init = {method, cache: 'no-store', credentials: 'same-origin', headers: {}};
  if (method !== 'GET') init.headers['X-CSRF-Token'] = W.csrf;
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  let response;
  try { response = await fetch(path, init); }
  catch {
    const error = new Error('You appear to be offline. Nothing was changed; try again when connected.');
    error.status = 0;
    throw error;
  }
  let data = null;
  try { data = await response.json(); } catch { /* Non-JSON error page. */ }
  if (response.status === 401) clearPrivateState('Your session ended. Sign in again to continue.');
  if (response.status === 403 && data?.account_origin_changed) clearPrivateState();
  if (!response.ok) {
    const detail = typeof data?.detail === 'string' ? data.detail : `Request failed (${response.status}). Try again.`;
    const error = new Error(detail);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

function applyAccount(res) {
  W.enabled = !!res.enabled;
  W.outcomeInsights = !!res.authenticated && res.outcome_insights === true;
  if (!W.outcomeInsights || W.csrf !== res.csrf_token) document.getElementById('wsOutcomeInsights')?.remove();
  if (res.authenticated) {
    W.authed = true;
    W.csrf = res.csrf_token;
    W.profile = res.profile;
    W.counts = res.counts;
    W.limits = res.limits || {};
    W.billing = res.billing;
    W.emailAvailable = res.email_available;
    W.emailAllowed = res.email_allowed;
  } else if (res.account_origin_changed) {
    clearPrivateState();
    toast('Workspace moved. Select Sign in to continue on the current site.');
  } else if (W.authed) {
    clearPrivateState('You were signed out on this device.');
  }
  renderAccountChrome();
}

async function loadAccount() {
  const response = await fetch('/api/account', {cache: 'no-store', credentials: 'same-origin'});
  if (!response.ok) throw new Error('Account status unavailable');
  applyAccount(await response.json());
}

function renderAccountChrome() {
  const btn = document.getElementById('accountBtn');
  const tab = document.getElementById('wsTab');
  btn.hidden = !W.enabled;
  tab.hidden = !W.authed;
  // Only a visible tab takes part in view navigation, so the guest DOM is unchanged.
  if (W.authed) {
    tab.dataset.view = 'workspace';
    tab.classList.toggle('active', S.view === 'workspace');
  } else {
    delete tab.dataset.view;
    tab.classList.remove('active');
    tab.removeAttribute('aria-current');
  }
  if (W.authed) {
    btn.textContent = W.profile?.display_name || 'Account';
    btn.title = 'Open your profile and data settings';
    btn.classList.remove('primary');
  } else {
    btn.textContent = 'Sign in';
    btn.title = 'Optional: sign in to sync scouts, an inbox and tracked roles across devices';
    btn.classList.add('primary');
  }
  const unread = W.authed ? W.counts.unread || 0 : 0;
  const count = document.getElementById('cnt-inbox');
  count.textContent = unread ? String(unread) : '';
  tab.setAttribute('aria-label', unread ? `Workspace, ${unread} unread inbox matches` : 'Workspace');
}

function clearPrivateState(message) {
  const wasAuthed = W.authed;
  Object.assign(W, {
    authed: false, csrf: '', profile: null, counts: {scouts: 0, tracked: 0, unread: 0}, inbox: null, scouts: null,
    billing: null, emailAvailable: false, emailAllowed: false, outcomeInsights: false, limits: {},
    tracked: null, matches: {}, editing: null, conflicts: {}, tab: 'inbox',
  });
  document.getElementById('wsOutcomeInsights')?.remove();
  renderAccountChrome();
  if (document.querySelector('#s-body [data-private]')) closeSheet();
  if (S.view === 'workspace') switchView('jobs');
  else if (wasAuthed && (S.view === 'jobs' || S.view === 'tracker' || S.view === 'scout')) renderMain();
  if (message && wasAuthed) toast(message);
}

function signIn(watch = false) {
  pingEvent('signin_click');
  const filters = new URLSearchParams();
  if (watch) filters.set('workspace','scouts');
  for (const key of ['company','q','loc']) if (S[key]) filters.set(key, S[key]);
  location.assign(filters.size ? '/auth/login?next=' + encodeURIComponent('/?' + filters) : '/auth/login');
}

export function accountButton() {
  if (!W.authed) return signIn();
  W.tab = 'profile';
  if (S.view === 'workspace') { renderDock(); renderMain(); }
  else switchView('workspace');
}

async function signOut() {
  try {
    await wsApi('/auth/logout', {method: 'POST'});
  } catch (error) {
    if (error.status !== 401) { toast(error.message); return; }
  }
  clearPrivateState('Signed out. Your private workspace was cleared from this page.');
}

function openOnboarding() {
  const p = W.profile || {};
  openSheet('Welcome to your workspace', 'A few choices before you start. You can change them anytime in Profile & data.', `
    <div data-private>
      <ol class="ws-steps">
        <li><strong>Save Scout criteria.</strong> Background checks start on by default. Uncheck below to pause them. Email requires a separate opt-in. No automatic applications.</li>
        <li><strong>Track roles on any device.</strong> Status and notes you add while signed in follow your account.</li>
        <li><strong>Your guest data stays on this browser.</strong> Resume text, the browser tracker, notes and referral drafts are not uploaded or copied.</li>
      </ol>
      <form class="ws-form" data-wsform="onboard">
        <label class="ws-field">Display name (optional)<input name="display_name" maxlength="60" autocomplete="nickname" value="${esc(p.display_name)}"></label>
        <label class="ws-check"><input type="checkbox" name="inbox_enabled" ${p.inbox_enabled ? 'checked' : ''}> Yes, check my saved scouts in the background and add new matches to my inbox</label>
        <p class="saved-search-note"><strong>Recommended:</strong> Check for inbox updates about every 30 minutes. New matches depend on the next index refresh.</p>
        <label class="ws-check"><input type="checkbox" name="metrics_opt_in" ${p.metrics_opt_in ? 'checked' : ''}> Help improve Ghostless: count my account as active on days I use these features. No search terms, roles or identity details are recorded.</label>
        <p class="saved-search-note" role="status" data-status></p>
        <button class="pill-btn primary">Get started</button>
      </form>
    </div>`);
}

export function renderWorkspaceHero(el) {
  const name = W.profile?.display_name;
  el.innerHTML = `<div><p class="eyebrow">Your workspace</p>
    <h1 class="hero-title">${name ? `Welcome back, ${esc(name)}` : 'Your job search, synced'}</h1>
    <p class="hero-sub">Saved scouts, new verified matches and tracked roles, private to your account and available on any device.</p></div>`;
}

export function renderWorkspaceDock(dock, sb) {
  const counts = {inbox: W.counts.unread, scouts: W.counts.scouts, tracked: W.counts.tracked};
  dock.innerHTML = `<div class="seg-nav" role="group" aria-label="Workspace sections" style="margin-bottom:12px">
    ${WS_TABS.map(([key, label]) => `<button class="seg-tab ${W.tab === key ? 'active' : ''}" aria-pressed="${W.tab === key}" data-ws="tab" data-tab="${key}">${label}${counts[key] ? ` <span class="n">${counts[key]}</span>` : ''}</button>`).join('')}
  </div>`;
  sb.innerHTML = `<span id="resultMeta" class="tnum" role="status"></span>
    <button class="text-action" data-ws="refresh">Refresh</button>
    <span class="privacy-note">${ICON.shield} Private to your account</span>`;
}

function updateWsMeta(text) {
  const meta = document.getElementById('resultMeta');
  if (meta) meta.textContent = text || (W.lastSync ? `Synced ${new Date(W.lastSync).toLocaleTimeString([], {timeStyle: 'short'})}` : '');
}

async function wsLoad(kind, force = false) {
  if (W[kind] && !force) return;
  const url = {inbox: '/api/me/inbox', scouts: '/api/me/scouts', tracked: '/api/me/tracked'}[kind];
  const result = await wsApi(url);
  W[kind] = result;
  if (kind === 'tracked') W.statuses = result.statuses;
  if (kind === 'inbox') W.counts.unread = result.unread;
  if (kind === 'scouts') W.counts.scouts = result.items.length;
  if (kind === 'tracked') W.counts.tracked = result.items.length;
  W.lastSync = Date.now();
  renderAccountChrome();
}

export async function renderWorkspace(m, request) {
  if (!W.authed) {
    m.innerHTML = `<div class="empty">Sign in to use your workspace. <button class="pill-btn primary" data-ws="signin">Sign in</button></div>`;
    return;
  }
  const needs = {inbox: ['inbox', 'scouts'], scouts: ['scouts'], tracked: ['tracked'], profile: []}[W.tab];
  if (needs.some(kind => !W[kind])) {
    m.innerHTML = `<div class="empty" role="status">Loading your ${W.tab === 'tracked' ? 'tracked roles' : W.tab}…</div>`;
    try {
      await Promise.all(needs.map(kind => wsLoad(kind)));
    } catch (error) {
      if (request !== renderRequest || S.view !== 'workspace') return;
      m.innerHTML = `<div class="empty" role="alert">${esc(error.message)}<br><button class="pill-btn" data-ws="refresh">Try again</button></div>`;
      return;
    }
    if (request !== renderRequest || S.view !== 'workspace' || !W.authed) return;
    renderWorkspaceDock(document.getElementById('dock'), document.getElementById('subbar'));
  }
  m.innerHTML = `<div class="ws">${{inbox: wsInboxHtml, scouts: wsScoutsHtml, tracked: wsTrackedHtml, profile: wsProfileHtml}[W.tab]()}</div>`;
  updateWsMeta();
  const panel = m.querySelector('#wsOutcomeInsights');
  if (panel) {
    try {
      const {mountOutcomeInsights} = await import('./outcome-insights.js');
      if (panel.isConnected) mountOutcomeInsights(panel, wsApi);
    } catch {
      panel.insertAdjacentHTML('beforeend', '<p role="alert">Employer insights could not load. Refresh Workspace.</p>');
    }
  }
}

function inboxChecksOff() {
  return !!W.profile && !W.profile.inbox_enabled;
}

function inboxOffBanner() {
  return inboxChecksOff() ? `<div class="panel" role="note"><p class="saved-search-note"><strong>Background checks are off.</strong> Your scouts are saved but not checked, so no baselines are set and no new matches arrive.</p><button class="pill-btn" data-ws="inbox-toggle" data-on="1">Turn on background checks</button></div>` : '';
}

function scoutOverLimit(s) {
  return W.scouts.items.filter(item => item.enabled).findIndex(item => item.id === s.id) >= W.limits.scouts;
}

function scoutNote(s) {
  if (!s.enabled) return 'Paused: this scout is not checked. Resume it to watch for new matches.';
  if (inboxChecksOff()) return 'Not checked: background checks are off for your account. Turn them on to set a baseline and receive new matches.';
  if (scoutOverLimit(s)) return 'Over your plan limit. Pause an earlier Scout to check this one.';
  return s.last_detail || 'Not checked yet.';
}

function scoutStatus(s) {
  if (!s.enabled) return ['muted', 'Paused'];
  if (inboxChecksOff()) return ['muted', 'Checks off'];
  if (scoutOverLimit(s)) return ['warn', 'Plan limit'];
  return {
    pending: ['muted', 'Waiting for first check'], ok: ['', 'Watching'], partial: ['warn', 'Watching · some sources skipped'],
    waiting: ['warn', 'Index refreshing · will retry'], error: ['warn', 'Last check failed · will retry'],
  }[s.last_status] || ['muted', s.last_status];
}

function wsInboxHtml() {
  const {items, unread, total} = W.inbox;
  const scouts = W.scouts.items;
  const tracked = new Set((W.tracked?.items || []).map(r => r.job_hash));
  const paused = inboxChecksOff();
  let body;
  if (!scouts.length) {
    body = `<div class="empty"><p><strong>No scouts yet.</strong> Save role, location or skill phrases and Ghostless will watch the live index for new verified listings.</p>
      <button class="pill-btn primary" data-ws="tab" data-tab="scouts">Create your first scout</button></div>`;
  } else if (!items.length) {
    body = `<div class="empty"><p><strong>No new matches yet.</strong> ${paused ? 'Nothing is checked while background checks are off.' : 'Each scout first records the listings that already match as a baseline. New verified listings appear here after later index refreshes (roughly every 30 minutes on hosted Ghostless).'}</p>
      <p class="saved-search-note">${scouts.map(s => `${esc(s.name)}: ${esc(scoutStatus(s)[1])}${s.last_checked_at ? ` · checked ${esc(fmtWhen(s.last_checked_at))}` : ''}`).join('<br>')}</p>
      <button class="pill-btn" data-ws="tab" data-tab="scouts">Review scouts &amp; current matches</button></div>`;
  } else {
    body = items.map(item => `
      <article class="card ws-item ${item.read_at ? '' : 'unread'}" aria-label="${esc(item.title)} at ${esc(item.company_name)}">
        <div><span class="ws-badge ${item.read_at ? 'muted' : ''}">${item.read_at ? 'Seen' : 'New'}</span>
          <span class="saved-search-note"> From “${esc(item.scout_name)}” · found ${esc(fmtWhen(item.created_at))}</span></div>
        <h3>${esc(item.title)}</h3>
        <p class="ws-meta">${esc(item.company_name)} · ${esc(item.location || 'Location not listed')}</p>
        <p class="saved-search-note">Matched: ${esc(item.evidence.join(' · '))}</p>
        <p class="saved-search-note">${item.index_first_seen_at ? `First indexed ${esc(fmtWhen(item.index_first_seen_at))} (not a publication date).` : 'First indexed time unknown.'} Confirm availability with the employer.</p>
        <div class="card-actions">
          ${safeUrl(item.url) ? `<a class="pill-btn primary" href="${safeUrl(item.url)}" target="_blank" rel="noopener noreferrer" data-ws="open" data-id="${esc(item.id)}">Open listing ${ICON.ext}<span class="sr-only"> (opens in a new tab)</span></a>` : 'Link unavailable'}
          ${tracked.has(item.job_hash) ? `<span class="pill-btn matched" aria-disabled="true">${ICON.check} Tracked</span>` : `<button class="pill-btn" data-ws="track" data-job="${esc(item.job_hash)}">Track</button>`}
          ${item.read_at ? '' : `<button class="pill-btn subtle" data-ws="read" data-id="${esc(item.id)}">Mark read</button>`}
          <button class="pill-btn subtle" data-ws="dismiss" data-id="${esc(item.id)}">Dismiss</button>
        </div>
      </article>`).join('');
  }
  return `<div class="ws-toolbar"><p role="status"><b>${unread} unread</b> · ${total} in inbox</p>
      ${unread ? '<button class="pill-btn" data-ws="read-all">Mark all read</button>' : ''}</div>
    ${inboxOffBanner()}
    ${W.emailAvailable ? `<p class="saved-search-note">Scout email digests: ${W.emailAllowed && W.profile.email_alerts_enabled && !paused ? 'on' : 'off'}. <button class="text-action" data-ws="tab" data-tab="profile">Email preferences</button></p>` : ''}
    ${body}`;
}

function scoutFields(s = {}) {
  return `<div class="ws-row">
      <label class="ws-field">Name (optional)<input name="name" maxlength="60" value="${esc(s.name)}" placeholder="Platform roles in Hyderabad"></label>
      <label class="ws-field">Show ages<select name="freshness">${Object.entries(FRESH_LABELS).map(([k, l]) => `<option value="${k}" ${(s.freshness || 'no_ghost') === k ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
    </div>
    <div class="ws-row">
      <label class="ws-field">Required phrases<input name="required" required maxlength="160" spellcheck="false" value="${esc(s.required)}" placeholder="engineer, Hyderabad"></label>
      <label class="ws-field">Preferred phrases<input name="preferred" maxlength="160" spellcheck="false" value="${esc(s.preferred)}" placeholder="senior, remote"></label>
      <label class="ws-field">Excluded phrases<input name="excluded" maxlength="160" spellcheck="false" value="${esc(s.excluded)}" placeholder="intern, contract"></label>
    </div>`;
}

function comparePlans() {
  const prices = W.billing?.monthly_prices;
  const label = W.billing?.enabled && prices ? `View Pro (₹${prices.INR} / US$${prices.USD} mo)` : 'Compare plans';
  return `<a class="pill-btn primary" href="/pricing">${esc(label)}</a>`;
}

function browserScout() {
  try {
    const saved = JSON.parse(localStorage.getItem(SCOUT_KEY));
    return saved && typeof saved.required === 'string' && typeof saved.preferred === 'string' &&
      typeof (saved.excluded ?? '') === 'string' ? saved : null;
  } catch { return null; }
}

function wsScoutsHtml() {
  const scouts = W.scouts.items;
  const limit = W.scouts.limit || W.limits.scouts || 10;
  const cards = scouts.map(s => {
    if (W.editing === s.id) {
      return `<article class="card"><form class="ws-form" data-wsform="edit-scout" data-id="${esc(s.id)}" aria-label="Edit ${esc(s.name)}">
        ${scoutFields(s)}
        <p class="saved-search-note">Changing phrases or ages starts a new baseline. Existing inbox items stay.</p>
        <p class="saved-search-note" role="status" data-status></p>
        <div class="card-actions"><button class="pill-btn primary">Save changes</button><button type="button" class="pill-btn" data-ws="cancel-edit">Cancel</button></div>
      </form></article>`;
    }
    const [tone, label] = scoutStatus(s);
    const view = W.matches[s.id];
    return `<article class="card" aria-label="Scout ${esc(s.name)}">
      <div class="ws-toolbar"><h3 class="ws-section-title" style="margin:0">${esc(s.name)}</h3><span class="ws-badge ${tone}">${esc(label)}</span></div>
      <p class="saved-search-note">Requires: ${esc(s.required.replaceAll(',', ', '))}${s.preferred ? ` · Prefers: ${esc(s.preferred.replaceAll(',', ', '))}` : ''}${s.excluded ? ` · Excludes: ${esc(s.excluded.replaceAll(',', ', '))}` : ''} · ${esc(FRESH_LABELS[s.freshness] || s.freshness)}</p>
      <p class="saved-search-note">${s.last_checked_at ? `Last checked ${esc(fmtWhen(s.last_checked_at))}. ` : ''}${esc(scoutNote(s))}</p>
      ${scoutOverLimit(s) ? comparePlans() : ''}
      <div class="card-actions">
        <button class="pill-btn" data-ws="check" data-id="${esc(s.id)}">Check now</button>
        <button class="pill-btn" data-ws="matches" data-id="${esc(s.id)}" aria-expanded="${!!view}">${view ? 'Hide current matches' : `Current matches (${s.last_match_count})`}</button>
        <button class="pill-btn" data-ws="pause" data-id="${esc(s.id)}">${s.enabled ? 'Pause' : 'Resume'}</button>
        <button class="pill-btn subtle" data-ws="edit" data-id="${esc(s.id)}">Edit</button>
        <button class="pill-btn subtle" data-ws="delete-scout" data-id="${esc(s.id)}">Delete</button>
      </div>
      ${!view ? '' : view.loading ? '<p role="status" class="saved-search-note">Loading current matches…</p>'
        : view.error ? `<p role="alert" class="saved-search-note">${esc(view.error)}</p>`
        : `<p class="saved-search-note" role="status">${view.total} verified matches among ${view.reviewed} recently indexed listings${view.excluded_unverified_sources ? `; ${view.excluded_unverified_sources} with failed or unknown source checks skipped` : ''}.</p>
          ${view.items.length ? `<ul class="ws-matches">${view.items.map(j => `<li><a ${safeUrl(j.url) ? `href="${safeUrl(j.url)}"` : ''} target="_blank" rel="noopener noreferrer">${esc(j.title)}</a> · ${esc(j.company_name)} · ${esc(j.location || 'Location not listed')}</li>`).join('')}</ul>` : '<p class="saved-search-note">No current matches. Try fewer required phrases.</p>'}`}
    </article>`;
  }).join('');
  const off = inboxChecksOff();
  return `${off && scouts.length ? inboxOffBanner() : ''}
    ${scouts.length >= limit ? `<p>Scout limit reached. ${comparePlans()}</p>` : ''}
    <details class="card" ${scouts.length ? '' : 'open'}>
      <summary class="ws-section-title" style="cursor:pointer;min-height:44px;display:flex;align-items:center">New scout (${scouts.length}/${limit})</summary>
      <form class="ws-form" data-wsform="new-scout">
        ${!scouts.length && browserScout() ? `<button type="button" class="pill-btn" data-ws="fill-scout">Fill form from this browser's Career Scout</button>` : ''}
        ${scoutFields()}
        <p class="saved-search-note">Separate phrases with commas. Every required phrase must appear in the title, company, location or department; any excluded phrase removes a listing. The same literal rules as Career scout. Rules, not AI.</p>
        ${off ? `<label class="ws-check"><input type="checkbox" name="enable_inbox"> Turn on background checks so my scouts set a baseline and new verified matches reach my inbox</label>
        <p class="saved-search-note">Background checks are off for your account. Without them the scout is saved but not checked.</p>` : ''}
        <p class="saved-search-note" role="status" data-status></p>
        <button class="pill-btn primary" ${scouts.length >= limit ? 'disabled' : ''}>${off ? 'Save scout' : 'Save scout &amp; set baseline'}</button>
      </form>
    </details>
    ${cards || '<p class="saved-search-note">Your saved scouts will appear here.</p>'}`;
}

function wsTrackedHtml() {
  const items = W.tracked.items;
  const filter = W.trackFilter;
  const shown = filter === 'ALL' ? items : items.filter(r => r.status === filter);
  const chips = ['ALL', ...W.statuses].map(k => {
    const n = k === 'ALL' ? items.length : items.filter(r => r.status === k).length;
    return `<button class="chip ${filter === k ? 'active' : ''}" aria-pressed="${filter === k}" data-ws="track-filter" data-status="${k}">${k === 'ALL' ? 'All' : TRACK_LABELS[k]} ${n}</button>`;
  }).join('');
  if (!items.length) {
    return `<div class="empty"><p><strong>No tracked roles yet.</strong> Use Track on an inbox match, or ⋯ → Track in workspace on any opening.</p>
      <p class="saved-search-note">Roles in this browser’s guest tracker are not copied automatically.</p>
      <button class="pill-btn" data-command="home">Browse openings</button></div>`;
  }
  return `<div class="chip-group" role="group" aria-label="Filter by status">${chips}</div>
    ${shown.map(r => {
      const conflict = W.conflicts[r.job_hash];
      return `<article class="card" aria-label="${esc(r.title)} at ${esc(r.company_name)}">
        <h3 class="ws-section-title" style="margin:0"><a ${safeUrl(r.url) ? `href="${safeUrl(r.url)}"` : ''} target="_blank" rel="noopener noreferrer">${esc(r.title)}<span class="sr-only"> (opens in a new tab)</span></a></h3>
        <p class="ws-meta">${esc(r.company_name)} · ${esc(r.location || 'Location not listed')} · updated ${esc(fmtWhen(r.updated_at))}</p>
        ${conflict ? `<div class="ws-conflict" role="alert"><p><strong>Changed on another device.</strong> Latest: ${conflict.theirs ? `${esc(TRACK_LABELS[conflict.theirs.status])}${conflict.theirs.note ? ` · “${esc(conflict.theirs.note)}”` : ''}` : 'removed'}.</p>
          <div class="card-actions"><button class="pill-btn" data-ws="conflict-theirs" data-job="${esc(r.job_hash)}">Use latest</button>
          ${conflict.theirs ? `<button class="pill-btn primary" data-ws="conflict-mine" data-job="${esc(r.job_hash)}">Keep my edit</button>` : ''}</div></div>` : ''}
        <form class="ws-form" data-wsform="track" data-job="${esc(r.job_hash)}">
          <div class="ws-row">
            <label class="ws-field" style="flex:0 1 220px">Status<select name="status">${W.statuses.map(k => `<option value="${k}" ${(conflict?.mine.status || r.status) === k ? 'selected' : ''}>${TRACK_LABELS[k]}</option>`).join('')}</select></label>
            <label class="ws-field">Private note<textarea name="note" maxlength="2000" rows="2">${esc(conflict?.mine.note ?? r.note)}</textarea></label>
          </div>
          <p class="saved-search-note" role="status" data-status></p>
          <div class="card-actions"><button class="pill-btn primary">Save</button><button type="button" class="pill-btn subtle" data-ws="untrack" data-job="${esc(r.job_hash)}">Remove</button></div>
        </form>
      </article>`;
    }).join('') || `<p class="saved-search-note">No roles with this status.</p>`}`;
}

function planHtml() {
  const b = W.billing;
  const pro = b.plan === 'pro';
  return `<section class="card" aria-labelledby="plan-title">
    <h2 class="ws-section-title" id="plan-title">${pro ? 'Pro' : 'Free'} plan</h2>
    <p class="ws-meta">${W.counts.scouts} / ${b.limits.scouts} Scouts · ${W.counts.tracked} / ${b.limits.tracked} tracked roles${pro ? ' · Priority JSON export' : ''}</p>
    <p class="saved-search-note">${b.enabled ? `${esc(b.provider)} · ${esc(b.status.replaceAll('_', ' '))}${b.current_period_end ? ` · Period ends ${esc(fmtWhen(b.current_period_end))}` : ''}${b.cancel_at_period_end && pro ? ' · Renewal canceled' : ''}` : 'Pro billing coming soon — Free tier is active'}</p>
    <div class="card-actions">
      <a class="pill-btn" href="/pricing">Compare plans</a>
      ${b.enabled && b.can_checkout ? `<button class="pill-btn primary" data-ws="checkout">${b.status === 'pending' ? 'Resume checkout' : 'Upgrade to Pro'}</button>` : ''}
      ${b.can_manage ? '<button class="pill-btn" data-ws="portal">Manage billing</button>' : ''}
      ${b.can_cancel ? '<button class="pill-btn" data-ws="cancel-renewal">Cancel renewal</button>' : ''}
    </div>
  </section>`;
}

function wsProfileHtml() {
  const p = W.profile;
  return `${planHtml()}<section class="card" aria-labelledby="wsProfileTitle">
      <h2 class="ws-section-title" id="wsProfileTitle">Profile &amp; preferences</h2>
      <form class="ws-form" data-wsform="profile">
        <label class="ws-field">Display name<input name="display_name" maxlength="60" autocomplete="nickname" value="${esc(p.display_name)}"></label>
        <label class="ws-check"><input type="checkbox" name="inbox_enabled" ${p.inbox_enabled ? 'checked' : ''}> Check my saved scouts in the background and fill my inbox</label>
        ${W.emailAllowed || p.notification_email ? `
          <label class="ws-field">Notification email<input type="email" name="notification_email" autocomplete="email" maxlength="254" placeholder="you@example.com" value="${esc(p.notification_email)}"></label>
          <label class="ws-check"><input type="checkbox" name="email_alerts_enabled" ${p.email_alerts_enabled && W.emailAllowed && p.notification_email_verified_at ? 'checked' : ''} ${W.emailAllowed && p.notification_email_verified_at ? '' : 'disabled'}> Email me a digest when a Scout adds new matches</label>
          <p class="saved-search-note">Save and verify your address before testing or enabling digests. Clear the address to remove it.</p>
          ${W.emailAllowed && p.notification_email ? (p.notification_email_verified_at ? '<button type="button" class="pill-btn" data-ws="test-email">Send test email</button>' : '<button type="button" class="pill-btn" data-ws="verify-email">Verify email</button>') : ''}` : ''}
        ${!W.emailAllowed ? `<p class="saved-search-note">${W.emailAvailable ? 'Scout email digests are a Pro feature. ' + comparePlans() : 'Email delivery is unavailable on this server.'}</p>` : ''}
        <label class="ws-check"><input type="checkbox" name="metrics_opt_in" ${p.metrics_opt_in ? 'checked' : ''}> Count my account in anonymous usage totals (active days and action counts only; turning this off deletes my activity days)</label>
        <p class="saved-search-note" role="status" data-status></p>
        <button class="pill-btn primary">Save preferences</button>
      </form>
    </section>
    ${W.outcomeInsights ? `<details class="card" id="wsOutcomeInsights">
      <summary class="ws-section-title" style="cursor:pointer;min-height:44px">Employer insights</summary>
    </details>` : ''}
    <section class="card" aria-labelledby="wsFeedbackTitle">
      <h2 class="ws-section-title" id="wsFeedbackTitle">Send feedback</h2>
      <form class="ws-form" data-wsform="feedback">
        <div class="ws-row">
          <label class="ws-field" style="flex:0 1 180px">Type<select name="kind"><option value="idea">Idea</option><option value="problem">Problem</option><option value="praise">Praise</option></select></label>
          <label class="ws-field">Message<textarea name="message" maxlength="1000" required rows="3" placeholder="What would make Ghostless more useful?"></textarea></label>
        </div>
        <p class="saved-search-note">Stored with your account so you can export or delete it. Please don’t include contact details or résumé text.</p>
        <p class="saved-search-note" role="status" data-status></p>
        <button class="pill-btn">Send feedback</button>
      </form>
    </section>
    <section class="card" aria-labelledby="wsDataTitle">
      <h2 class="ws-section-title" id="wsDataTitle">Your data</h2>
      <p class="saved-search-note">These controls affect only your Ghostless account data. Your identity provider account is not changed.</p>
      <div class="card-actions">
        <a class="pill-btn" href="/api/me/export" download="ghostless-account-export.json">Export my data (JSON)</a>
        <button class="pill-btn" data-ws="signout">Sign out</button>
      </div>
      <details class="ws-conflict ws-danger" style="margin-top:14px">
        <summary style="cursor:pointer;min-height:44px;display:flex;align-items:center;font-weight:600">Delete my Ghostless data</summary>
        <form class="ws-form" data-wsform="delete" style="margin-top:8px">
          <p class="saved-search-note">Permanently deletes your profile, scouts, inbox, tracked roles, notes, feedback and sessions. This cannot be undone. Guest data on this browser is not affected.</p>
          <p class="saved-search-note">Cancel any paid renewal before deleting. An active renewal blocks deletion.</p>
          <label class="ws-field">Type “${DELETE_PHRASE}” to confirm<input name="confirm" autocomplete="off" spellcheck="false"></label>
          <p class="saved-search-note" role="status" data-status></p>
          <button class="pill-btn danger">Delete permanently</button>
        </form>
      </details>
    </section>`;
}

function formStatus(form, text) {
  const status = form.querySelector('[data-status]');
  if (status) status.textContent = text;
}

async function wsRerender(focusSelector) {
  if (S.view !== 'workspace') return;
  renderDock();
  await renderMain();
  if (focusSelector) document.querySelector(focusSelector)?.focus({preventScroll: false});
}

async function trackRole(jobHash, button) {
  if (button) button.disabled = true;
  try {
    await wsApi(`/api/me/tracked/${encodeURIComponent(jobHash)}`, {method: 'PUT', body: {status: 'SAVED', note: ''}});
    W.counts.tracked += 1;
    W.tracked = null;
    toast('Tracked in your workspace');
    if (S.view === 'workspace') {
      await wsLoad('tracked', true).catch(() => {});
      await wsRerender();
    } else if (button) {
      button.textContent = 'Tracked ✓';
    }
  } catch (error) {
    if (button) button.disabled = false;
    if (button && error.status === 429) {
      const wall = button.closest('.card') || button.parentElement;
      if (!wall.querySelector('[data-plan-wall]')) wall.insertAdjacentHTML('beforeend', `<p data-plan-wall role="status">${esc(error.message)} ${comparePlans()}</p>`);
    }
    toast(error.status === 409 ? 'Already tracked in your workspace.' : error.message);
  }
  renderAccountChrome();
}

async function updateProfile(changes, form) {
  try {
    const res = await wsApi('/api/me/profile', {method: 'PUT', body: {base_version: W.profile.version, ...changes}});
    W.profile = res.profile;
    renderAccountChrome();
    return true;
  } catch (error) {
    if (error.status === 409 && error.data?.current) {
      W.profile = error.data.current;
      const msg = 'Your profile changed on another device. The latest version is shown; review and save again.';
      if (form) formStatus(form, msg); else toast(msg);
      if (S.view === 'workspace' && W.tab === 'profile') await wsRerender();
    } else if (form) formStatus(form, error.message);
    else toast(error.message);
    return false;
  }
}

function scoutSavedMessage(s) {
  if (s.baseline_done) return `Scout saved. Baseline: ${s.last_match_count} current matches. New matches will appear in your inbox.`;
  if (inboxChecksOff()) return 'Scout saved but not checked: background checks are off. Turn them on in your inbox or Profile & data to start watching.';
  return 'Scout saved. It will be checked when the index is ready.';
}

function scoutBody(form) {
  const f = new FormData(form);
  return {name: f.get('name').trim(), required: f.get('required'), preferred: f.get('preferred'), excluded: f.get('excluded'), freshness: f.get('freshness')};
}

function replaceScout(scout) {
  const list = W.scouts.items;
  const index = list.findIndex(s => s.id === scout.id);
  if (index >= 0) list[index] = scout; else list.push(scout);
}

async function saveTrackEdit(jobHash, mine, baseVersion, form) {
  try {
    const res = await wsApi(`/api/me/tracked/${encodeURIComponent(jobHash)}`, {method: 'PUT', body: {base_version: baseVersion, ...mine}});
    const index = W.tracked.items.findIndex(r => r.job_hash === jobHash);
    W.tracked.items[index] = res.role;
    delete W.conflicts[jobHash];
    await wsRerender();
    toast('Saved');
  } catch (error) {
    if (error.status === 409) {
      W.conflicts[jobHash] = {mine, theirs: error.data?.current || null};
      await wsRerender(`[data-ws="conflict-theirs"][data-job="${CSS.escape(jobHash)}"]`);
    } else if (form) formStatus(form, error.message);
    else toast(error.message);
  }
}

export async function wsSubmit(form) {
  const kind = form.dataset.wsform;
  const button = form.querySelector('button:not([type="button"])');
  if (button?.disabled) return;
  if (button) button.disabled = true;
  formStatus(form, 'Saving…');
  try {
    if (kind === 'onboard' || kind === 'profile') {
      const f = new FormData(form);
      const changes = {display_name: f.get('display_name').trim(), inbox_enabled: f.has('inbox_enabled'), metrics_opt_in: f.has('metrics_opt_in')};
      if (f.has('notification_email')) {
        changes.notification_email = f.get('notification_email').trim();
        changes.email_alerts_enabled = f.has('email_alerts_enabled');
      }
      if (kind === 'onboard') changes.onboarded = true;
      const addressChanged = f.has('notification_email') && changes.notification_email !== W.profile.notification_email;
      if (await updateProfile(changes, form)) {
        if (kind === 'onboard') {
          closeSheet();
          W.tab = 'scouts';
          switchView('workspace');
          toast('You are all set. Save your first scout below.');
        } else {
          if (addressChanged) {
            await wsRerender('[data-ws="verify-email"]');
            form = document.querySelector('[data-wsform="profile"]');
          }
          if (form) formStatus(form, 'Preferences saved.');
          renderHero();
        }
      }
    } else if (kind === 'new-scout') {
      if (form.elements.enable_inbox?.checked && !(await updateProfile({inbox_enabled: true}, form))) return;
      const res = await wsApi('/api/me/scouts', {method: 'POST', body: scoutBody(form)});
      replaceScout(res.scout);
      W.counts.scouts = W.scouts.items.length;
      W.inbox = null;
      toast(scoutSavedMessage(res.scout));
      await wsRerender();
    } else if (kind === 'edit-scout') {
      const id = form.dataset.id;
      const current = W.scouts.items.find(s => s.id === id);
      try {
        const res = await wsApi(`/api/me/scouts/${encodeURIComponent(id)}`, {method: 'PUT', body: {base_version: current.version, ...scoutBody(form)}});
        replaceScout(res.scout);
        W.editing = null;
        delete W.matches[id];
        toast('Scout updated');
        await wsRerender();
      } catch (error) {
        if (error.status !== 409) throw error;
        W.editing = null;
        if (error.data?.current) { replaceScout(error.data.current); toast('This scout changed on another device. Showing the latest version; edit again if needed.'); }
        else { W.scouts.items = W.scouts.items.filter(s => s.id !== id); toast('This scout was deleted on another device.'); }
        await wsRerender();
      }
    } else if (kind === 'track') {
      const job = form.dataset.job;
      const role = W.tracked.items.find(r => r.job_hash === job);
      const f = new FormData(form);
      await saveTrackEdit(job, {status: f.get('status'), note: f.get('note')}, role.version, form);
    } else if (kind === 'feedback') {
      const f = new FormData(form);
      await wsApi('/api/me/feedback', {method: 'POST', body: {kind: f.get('kind'), message: f.get('message')}});
      form.reset();
      formStatus(form, 'Thank you! Your feedback was sent.');
    } else if (kind === 'delete') {
      const phrase = new FormData(form).get('confirm').trim().toLowerCase();
      if (phrase !== DELETE_PHRASE) { formStatus(form, `Type “${DELETE_PHRASE}” exactly to confirm.`); return; }
      await wsApi('/api/me/delete', {method: 'POST', body: {confirm: phrase}});
      clearPrivateState('Your Ghostless account data was permanently deleted.');
    }
  } catch (error) {
    if (form.isConnected) formStatus(form, error.message);
    else toast(error.message);
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

export async function wsAction(el, event) {
  const action = el.dataset.ws;
  const id = el.dataset.id;
  try {
    if (action === 'signin') return signIn(true);
    if (action === 'fill-scout') {
      const saved = browserScout();
      if (!saved) return formStatus(el.form, 'This browser goal is unavailable.');
      for (const key of planFields) el.form.elements[key].value = saved[key] || '';
      el.form.elements.required.focus();
      return formStatus(el.form, 'Review these phrases. Nothing is uploaded until you save.');
    }
    if (action === 'signout') return signOut();
    if (action === 'test-email' || action === 'verify-email') {
      const form = el.form;
      if (!W.profile.notification_email || form.elements.notification_email.value.trim() !== W.profile.notification_email) {
        return formStatus(form, 'Save your notification address before testing.');
      }
      el.disabled = true;
      formStatus(form, 'Sending email…');
      const path = action === 'test-email' ? 'test' : 'request-verification';
      try { formStatus(form, (await wsApi('/api/me/email/' + path, {method:'POST'})).detail); }
      catch (error) { formStatus(form, error.message); }
      finally { el.disabled = false; }
      return;
    }
    if (action === 'portal' || action === 'checkout' || action === 'cancel-renewal') {
      if (action === 'cancel-renewal' && !confirm('Cancel renewal at the end of this billing period?')) return;
      el.disabled = true;
      try {
        if (action !== 'cancel-renewal') {
          if (action === 'checkout') pingEvent('checkout_click');
          const result = await wsApi('/api/me/billing/' + action, {method:'POST'});
          location.assign(result.url);
        } else {
          await wsApi('/api/me/billing/cancel', {method:'POST'});
          await loadAccount();
          await wsRerender('[data-ws="tab"][data-tab="profile"]');
          toast('Cancellation requested for the end of your billing period.');
        }
      } finally { el.disabled = false; }
      return;
    }
    if (action === 'tab') {
      W.tab = el.dataset.tab;
      W.editing = null;
      if (S.view !== 'workspace') return switchView('workspace');
      return wsRerender(`[data-ws="tab"][data-tab="${W.tab}"]`);
    }
    if (action === 'refresh') {
      W.inbox = W.scouts = W.tracked = null;
      W.matches = {};
      await loadAccount().catch(() => {});
      return wsRerender('[data-ws="refresh"]');
    }
    if (action === 'track') return trackRole(el.dataset.job, el);
    if (action === 'open') {
      if (W.inbox?.items.find(i => i.id === id && !i.read_at)) {
        wsApi('/api/me/inbox/read', {method: 'POST', body: {ids: [id]}}).then(() => {
          const item = W.inbox?.items.find(i => i.id === id);
          if (item) { item.read_at = new Date().toISOString(); W.inbox.unread -= 1; W.counts.unread = W.inbox.unread; }
          renderAccountChrome();
          wsRerender();
        }).catch(() => {});
      }
      return;
    }
    if (action === 'read' || action === 'read-all') {
      event.preventDefault();
      await wsApi('/api/me/inbox/read', {method: 'POST', body: action === 'read' ? {ids: [id]} : {all: true}});
      await wsLoad('inbox', true);
      return wsRerender(action === 'read-all' ? '[data-ws="tab"][data-tab="inbox"]' : null);
    }
    if (action === 'dismiss') {
      await wsApi(`/api/me/inbox/${encodeURIComponent(id)}`, {method: 'DELETE'});
      await wsLoad('inbox', true);
      return wsRerender('[data-ws="tab"][data-tab="inbox"]');
    }
    if (action === 'inbox-toggle') {
      if (await updateProfile({inbox_enabled: el.dataset.on === '1'})) {
        if (S.view === 'scout') el.remove();
        toast('Background checks are on. Use Check now on a scout to set its baseline right away, or wait for the next background run.');
        return wsRerender();
      }
      return;
    }
    const scout = W.scouts?.items.find(s => s.id === id);
    if (action === 'check' && scout) {
      el.disabled = true;
      el.textContent = 'Checking…';
      try {
        const res = await wsApi(`/api/me/scouts/${encodeURIComponent(id)}/check`, {method: 'POST'});
        replaceScout(res.scout);
        W.inbox = null;
        delete W.matches[id];
        await loadAccount().catch(() => {});
        toast(res.scout.last_detail || 'Checked');
      } catch (error) {
        if (error.data?.scout) replaceScout(error.data.scout);
        toast(error.message);
      }
      return wsRerender(`[data-ws="check"][data-id="${CSS.escape(id)}"]`);
    }
    if (action === 'matches' && scout) {
      if (W.matches[id]) { delete W.matches[id]; return wsRerender(`[data-ws="matches"][data-id="${CSS.escape(id)}"]`); }
      W.matches[id] = {loading: true};
      await wsRerender(`[data-ws="matches"][data-id="${CSS.escape(id)}"]`);
      try { W.matches[id] = await wsApi(`/api/me/scouts/${encodeURIComponent(id)}/matches`); }
      catch (error) { W.matches[id] = {error: error.message}; }
      return wsRerender(`[data-ws="matches"][data-id="${CSS.escape(id)}"]`);
    }
    if (action === 'pause' && scout) {
      try {
        const res = await wsApi(`/api/me/scouts/${encodeURIComponent(id)}`, {method: 'PUT', body: {base_version: scout.version, enabled: !scout.enabled}});
        replaceScout(res.scout);
        toast(res.scout.enabled ? 'Scout resumed' : 'Scout paused. It will not be checked until resumed.');
      } catch (error) {
        if (error.status !== 409) throw error;
        if (error.data?.current) replaceScout(error.data.current);
        else W.scouts.items = W.scouts.items.filter(s => s.id !== id);
        toast('This scout changed on another device. Showing the latest version.');
      }
      return wsRerender(`[data-ws="pause"][data-id="${CSS.escape(id)}"]`);
    }
    if (action === 'edit' && scout) { W.editing = id; return wsRerender('[data-wsform="edit-scout"] input[name="name"]'); }
    if (action === 'cancel-edit') { const was = W.editing; W.editing = null; return wsRerender(was ? `[data-ws="edit"][data-id="${CSS.escape(was)}"]` : null); }
    if (action === 'delete-scout' && scout) {
      if (!confirm(`Delete the scout “${scout.name}”? Inbox items it already found stay until you dismiss them.`)) return;
      try { await wsApi(`/api/me/scouts/${encodeURIComponent(id)}`, {method: 'DELETE'}); }
      catch (error) { if (error.status !== 404) throw error; }
      W.scouts.items = W.scouts.items.filter(s => s.id !== id);
      W.counts.scouts = W.scouts.items.length;
      toast('Scout deleted');
      renderAccountChrome();
      return wsRerender('[data-ws="tab"][data-tab="scouts"]');
    }
    if (action === 'track-filter') { W.trackFilter = el.dataset.status; return wsRerender(`[data-ws="track-filter"][data-status="${el.dataset.status}"]`); }
    const job = el.dataset.job;
    const role = W.tracked?.items.find(r => r.job_hash === job);
    if (action === 'untrack' && role) {
      if (!confirm(`Remove “${role.title}” from your tracked roles? Its note will be deleted.`)) return;
      try {
        await wsApi(`/api/me/tracked/${encodeURIComponent(job)}?base_version=${role.version}`, {method: 'DELETE'});
        W.tracked.items = W.tracked.items.filter(r => r.job_hash !== job);
        W.counts.tracked = W.tracked.items.length;
        toast('Removed from tracked roles');
      } catch (error) {
        if (error.status !== 409) throw error;
        W.conflicts[job] = {mine: {status: role.status, note: role.note}, theirs: error.data?.current || null};
      }
      renderAccountChrome();
      return wsRerender('[data-ws="tab"][data-tab="tracked"]');
    }
    if (action === 'conflict-theirs' && role) {
      const theirs = W.conflicts[job]?.theirs;
      delete W.conflicts[job];
      if (theirs) Object.assign(role, theirs);
      else { W.tracked.items = W.tracked.items.filter(r => r.job_hash !== job); W.counts.tracked = W.tracked.items.length; }
      return wsRerender();
    }
    if (action === 'conflict-mine' && role) {
      const {mine, theirs} = W.conflicts[job];
      Object.assign(role, theirs);
      return saveTrackEdit(job, mine, theirs.version, null);
    }
    if (action === 'save-scout-run' && scoutRun) {
      el.disabled = true;
      const res = await wsApi('/api/me/scouts', {method: 'POST', body: {
        required: scoutRun.required.join(','), preferred: scoutRun.preferred.join(','),
        excluded: scoutRun.excludedTerms.join(','), freshness: 'all',
      }});
      W.scouts = null;
      W.counts.scouts += 1;
      renderAccountChrome();
      el.outerHTML = `<button class="pill-btn primary" data-ws="tab" data-tab="inbox">Open Workspace Inbox →</button>
        ${inboxChecksOff() ? '<button class="pill-btn" data-ws="inbox-toggle" data-on="1">Turn on background checks</button>' : ''}`;
      toast(scoutSavedMessage(res.scout));
    }
  } catch (error) {
    if (el.isConnected) el.disabled = false;
    toast(error.message);
  }
}

async function wsSync() {
  if (!W.enabled || document.visibilityState !== 'visible' || Date.now() - W.lastPoll < 15000) return;
  W.lastPoll = Date.now();
  const before = JSON.stringify(W.counts);
  try { await loadAccount(); } catch { return; }
  if (!W.authed || S.view !== 'workspace') return;
  // Never replace what the user is editing; the next idle sync picks up remote changes.
  const busy = document.querySelector('#main :focus') && document.activeElement.matches('input, textarea, select')
    || W.editing || Object.keys(W.conflicts).length || document.querySelector('#wsOutcomeInsights[open]');
  if (!busy && (JSON.stringify(W.counts) !== before || Date.now() - W.lastSync > 60000)) {
    W.inbox = W.scouts = W.tracked = null;
    await wsRerender();
  }
}
document.addEventListener('visibilitychange', wsSync);
setInterval(wsSync, 120000);

export async function initAccount() {
  const params = new URLSearchParams(location.search);
  const proof = location.hash.match(/^#verify=([a-f0-9]{64})$/)?.[1];
  if (proof) history.replaceState(null, '', location.pathname + location.search);
  const outcome = params.get('signin');
  if (outcome !== null) {
    params.delete('signin');
    history.replaceState(null, '', location.pathname + (params.toString() ? `?${params}` : ''));
  }
  try { await loadAccount(); } catch { return; }
  if (!W.authed) {
    if (proof) toast('Sign in, then reopen the verification link in this browser.');
    if (outcome && SIGNIN_MESSAGES[outcome] && outcome !== 'ok') toast(SIGNIN_MESSAGES[outcome]);
    return;
  }
  if (proof) {
    try {
      await wsApi('/api/me/email/verify', {method:'POST', body:{token:proof}});
      await loadAccount();
      toast('Email verified. You can now enable Scout digests.');
    } catch (error) { toast(error.message); }
  }
  if (S.view === 'jobs' || S.view === 'scout') await renderMain();
  if (outcome === 'welcome' || (outcome && !W.profile.onboarded)) {
    openOnboarding();
    document.querySelector('#s-body [name="display_name"]')?.focus({preventScroll: true});
  } else if (['profile','inbox','scouts'].includes(params.get('workspace'))) {
    W.tab = params.get('workspace');
    switchView('workspace');
  } else if (outcome === 'ok') toast(SIGNIN_MESSAGES.ok);
}
