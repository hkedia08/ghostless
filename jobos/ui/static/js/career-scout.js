import { closeSheet, copyText } from './drawers.js';
import { LS_KEYS, S, esc, pingEvent, publicBase, toast } from './core.js';
import { getLocalStatus, loadLocalTracker, lockHelp, trackerKey, withBrowserLock } from './storage.js';
import { renderDock, switchView } from './search-ui.js';
import { displayLocation, isExampleJob, listingLinks } from './feeds-metrics.js';
import { roleTerms } from './role-evidence.js';
import { recordedApplication } from './tracker-data.js';
import { W } from './workspace.js';
import { renderJobCard } from './results.js';
import { markJobStatus } from './job-actions.js';

export const SCOUT_KEY = 'ghostless_scout_v1';
export let scoutRun = null;
let scoutCheck = null;
let scoutBaselineRaw = null;
let stopPlanner = null;
export let stopSetup = null;
// Pass identical options to availability() and create() so the browser checks the same model.
const aiOptions = {
  expectedInputs: [{type: 'text', languages: ['en']}],
  expectedOutputs: [{type: 'text', languages: ['en']}],
};
window.addEventListener('pagehide', () => {
  stopPlanner?.();
  stopSetup?.();
  if (document.getElementById('prepDraft')) closeSheet();
});

let serverAiHost = null;
export function scoutAiDisclosure() {
  const el = document.getElementById('scoutAiDisclosure');
  if (el) el.textContent = serverAiHost
    ? `, unless you choose Suggest with server AI, which sends only your typed goal to ${serverAiHost}` : '';
}

export function invalidateScout() {
  stopPlanner?.();
  scoutCheck?.abort();
  scoutCheck = null;
  scoutRun = null;
  if (S.view === 'scout') renderScoutResults(document.getElementById('main'));
}

function staleScout(status) {
  invalidateScout();
  status.textContent = 'Scout changed in another tab. Reopen Scout to load that goal before checking or forgetting it.';
  status.parentElement.querySelector('#scoutCriteria button').disabled = false;
}

window.addEventListener('storage', event => {
  if (event.key === LS_KEYS.tracker || event.key === null) {
    loadLocalTracker();
    // Refresh the cards, never the open note editor or its captured version.
    if (S.view === 'scout' && scoutRun) renderScoutResults(document.getElementById('main'));
  }
  if (S.view === 'scout' && (event.key === SCOUT_KEY || event.key === null) &&
      localStorage.getItem(SCOUT_KEY) !== scoutBaselineRaw) {
    const status = document.getElementById('scoutStatus');
    if (status) staleScout(status);
  }
});

export function scoutTerms(value) {
  return [...new Set(value.toLowerCase().split(',').map(t => t.trim()).filter(Boolean))].sort();
}

export const planFields = ['required', 'preferred', 'excluded'];
const planSchema = {
  type: 'object', additionalProperties: false, required: planFields,
  properties: Object.fromEntries(planFields.map(key => [key, {
    type: 'array', minItems: key === 'required' ? 1 : 0, maxItems: 6,
    items: {type: 'string', minLength: 1, maxLength: 48},
  }])),
};

// Whole-token grounding, mirrored by scout.phrase_grounded: `go` is not inside `Django`, `c` is not `C++`.
export function phraseGrounded(goal, phrase) {
  const text = goal.toLowerCase(), needle = phrase.toLowerCase();
  if (!needle) return false;
  const word = ch => !!ch && /^[\p{L}\p{N}_]$/u.test(ch);
  const first = needle.match(/^./su)[0], last = needle.match(/.$/su)[0];
  for (let start = text.indexOf(needle); start !== -1; start = text.indexOf(needle, start + 1)) {
    const end = start + needle.length;
    const before = text.slice(0, start).match(/.$/su)?.[0], after = text.slice(end).match(/^./su)?.[0];
    if ((!word(first) || !word(before)) && (!word(last) || !(word(after) || after === '+' || after === '#'))) return true;
  }
  return false;
}

export function validatePlan(text, goal) {
  const plan = JSON.parse(text);
  if (!plan || Array.isArray(plan) || Object.keys(plan).length !== planFields.length) throw new Error();
  const seen = new Set();
  for (const key of planFields) {
    const terms = plan[key];
    if (!Array.isArray(terms) || terms.length > 6 || (key === 'required' && !terms.length)) throw new Error();
    for (const term of terms) {
      if (typeof term !== 'string' || !term.trim() || term !== term.trim() || term.length > 48 ||
          /[,\p{C}<>]/u.test(term) || !/[\p{L}\p{N}]/u.test(term) ||
          !phraseGrounded(goal, term) || seen.has(term.toLowerCase())) throw new Error();
      seen.add(term.toLowerCase());
    }
    if (terms.join(', ').length > 160) throw new Error();
  }
  return plan;
}

function setupPlanner(dock, form) {
  const goal = dock.querySelector('#plainGoal');
  const start = dock.querySelector('#planGoal');
  const cancel = dock.querySelector('#cancelPlan');
  const status = dock.querySelector('#planStatus');
  const review = dock.querySelector('#planReview');
  const setup = dock.querySelector('#aiSetup');
  const setupStart = dock.querySelector('#setupAi');
  const setupCancel = dock.querySelector('#cancelSetup');
  const progress = dock.querySelector('#setupProgress');
  const serverBox = dock.querySelector('#serverAi');
  const serverStart = dock.querySelector('#serverPlan');
  const serverNote = dock.querySelector('#serverAiNote');
  const manual = 'Enter your phrases manually below.';
  function showProposal(plan, label) {
    review.innerHTML = `<p class="saved-search-note">${esc(label)} · Check the meaning of every phrase, especially exclusions. Nothing saved or checked.</p>
      <div class="scout-form">${planFields.map(key => `<label>Proposed ${key}<input maxlength="160" autocomplete="off" spellcheck="false" value="${esc(plan[key].join(', '))}"></label>`).join('')}</div>
      <button type="button" class="text-action">Use these criteria</button>`;
    review.hidden = false;
    status.textContent = 'Review and edit the proposal before using it.';
    review.querySelector('button').addEventListener('click', () => {
      const values = [...review.querySelectorAll('input')].map(el => el.value);
      values.forEach((value, i) => { form.elements[i].value = value; });
      form.dispatchEvent(new Event('input'));
      form.elements[0].focus();
    });
    review.querySelector('input').focus();
  }
  fetch('/api/scout/plan/status', {cache: 'no-store'})
    .then(r => r.ok ? r.json() : Promise.reject())
    .then(info => {
      if (!serverBox.isConnected) return;
      if (info.enabled === true && typeof info.host === 'string' && typeof info.model === 'string') {
        serverNote.textContent = `Server AI is configured by this site’s operator: ${info.host}, model ${info.model}. ` +
          'Choosing it sends your goal text (up to 500 characters) once from this server to that service. It is not on-device; ' +
          'the provider’s terms apply. Ghostless does not store or log it.';
        serverStart.hidden = false;
        serverBox.hidden = false;
        serverAiHost = info.host;
      } else {
        serverAiHost = null; // Disabled: the option simply isn't offered.
      }
      scoutAiDisclosure();
    })
    .catch(() => { serverAiHost = null; scoutAiDisclosure(); });
  serverStart.addEventListener('click', async () => {
    stopPlanner?.();
    if (stopSetup) {
      status.textContent = 'Finish or cancel on-device AI setup first.';
      return;
    }
    if (scoutCheck) {
      status.textContent = 'Wait for the current check to finish or edit a criterion to cancel it.';
      return;
    }
    const input = goal.value.trim();
    if (!input || goal.value.length > 500) {
      status.textContent = 'Describe your goal in 1–500 characters first.';
      return;
    }
    const controller = new AbortController();
    const {signal} = controller;
    function release() {
      clearTimeout(timer);
      serverStart.disabled = start.disabled = false;
      cancel.hidden = true;
    }
    function stop(message = '') {
      controller.abort();
      release();
      review.hidden = true;
      review.replaceChildren();
      status.textContent = message;
      stopPlanner = null;
    }
    stopPlanner = stop;
    const timer = setTimeout(() => stop(`Server AI timed out. ${manual}`), 20000);
    cancel.addEventListener('click', () => { stop(`Planning cancelled. ${manual}`); serverStart.focus(); }, {signal});
    serverStart.disabled = start.disabled = true;
    cancel.hidden = false;
    status.textContent = 'Sending your goal to server AI… 20 second limit.';
    try {
      const response = await fetch('/api/scout/plan', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, cache: 'no-store', signal,
        body: JSON.stringify({goal: input}),
      });
      const data = await response.json().catch(() => ({}));
      if (signal.aborted) return;
      if (!response.ok) {
        const detail = typeof data.detail === 'string' && data.detail.length < 200 ? data.detail : 'Server AI could not produce a proposal.';
        stop(`${detail} ${manual}`);
        return;
      }
      const plan = validatePlan(JSON.stringify(data.plan), input);
      release();
      showProposal(plan, 'Server AI proposal');
    } catch {
      if (!signal.aborted) stop(`Server AI could not produce a valid proposal. ${manual}`);
    }
  });
  function offerSetup(downloading) {
    setup.hidden = false;
    status.textContent = downloading
      ? 'Your browser is already downloading its on-device AI. Select Set up on-device AI to follow progress, or enter phrases manually below.'
      : 'On-device AI is not set up in this browser. Nothing was downloaded. You can set it up below or enter phrases manually.';
  }
  setupStart.addEventListener('click', async () => {
    stopPlanner?.();
    stopSetup?.();
    const controller = new AbortController();
    let session;
    const finish = message => {
      controller.abort();
      session?.destroy();
      session = null;
      setupStart.disabled = start.disabled = serverStart.disabled = false;
      setupCancel.hidden = true;
      progress.hidden = true;
      status.textContent = message;
      stopSetup = null;
    };
    stopSetup = () => finish('');
    setupCancel.addEventListener('click', () => {
      finish(`Setup cancelled. Your browser may keep or later resume a partial download. ${manual}`);
      setupStart.focus();
    }, {signal: controller.signal});
    setupStart.disabled = start.disabled = serverStart.disabled = true;
    setupCancel.hidden = false;
    progress.removeAttribute('value');
    progress.hidden = false;
    status.textContent = 'Checking on-device AI setup…';
    try {
      const model = globalThis.LanguageModel;
      const availability = await model?.availability(aiOptions);
      if (controller.signal.aborted) return;
      if (availability === 'available') {
        finish('On-device AI is ready. Select Suggest criteria on device when you want a proposal.');
        setup.hidden = true;
        start.focus();
        return;
      }
      if (availability !== 'downloadable' && availability !== 'downloading') {
        finish(`On-device AI is unavailable in this browser or on this device. ${manual}`);
        setup.hidden = true;
        return;
      }
      status.textContent = 'Setting up on-device AI. Your browser controls the download. Keep this page open.';
      session = await model.create({
        ...aiOptions,
        signal: controller.signal,
        monitor(m) {
          m.addEventListener('downloadprogress', event => {
            if (controller.signal.aborted || !Number.isFinite(event.loaded)) return;
            const loaded = Math.min(1, Math.max(0, event.loaded));
            if (loaded < 1) {
              progress.value = loaded;
              status.textContent = `Downloading on-device AI: ${Math.floor(loaded * 100)}%. Keep this page open.`;
            } else {
              progress.removeAttribute('value');
              status.textContent = 'Download complete. Your browser is preparing the model…';
            }
          });
        },
      });
      if (controller.signal.aborted) { session.destroy(); return; }
      finish('On-device AI is ready. Your goal was not used. Select Suggest criteria on device when you want a proposal.');
      setup.hidden = true;
      start.focus();
    } catch (error) {
      if (controller.signal.aborted) return;
      const reasons = {
        NotAllowedError: 'Your browser blocked setup. It may require a click or site permission.',
        QuotaExceededError: 'There is not enough free storage for the browser model.',
        NetworkError: 'The browser download failed. Check your connection and try again.',
        NotSupportedError: 'This browser cannot set up the requested model.',
      };
      finish(`${reasons[error?.name] || 'On-device AI setup did not complete.'} ${manual}`);
    }
  });
  dock.querySelectorAll('[data-add-phrase]').forEach((button, index) => {
    button.addEventListener('click', () => {
      const phrase = goal.value.slice(goal.selectionStart, goal.selectionEnd).trim();
      const field = form.elements[index];
      const value = [field.value.trim(), phrase].filter(Boolean).join(', ');
      if (!phrase || /[,\r\n]/.test(phrase) || value.length > field.maxLength) {
        status.textContent = 'Select one phrase in your goal, without commas or line breaks. Each field holds up to 160 characters.';
        goal.focus();
        return;
      }
      field.value = value;
      form.dispatchEvent(new Event('input'));
      status.textContent = `Added to ${button.dataset.addPhrase} phrases. Review the criteria before checking.`;
    });
  });
  goal.addEventListener('input', () => {
    stopPlanner?.();
    status.textContent = 'Your goal is a scratchpad. Only the criteria below are checked.';
  });
  start.addEventListener('click', async () => {
    stopPlanner?.();
    if (stopSetup) {
      status.textContent = 'Finish or cancel on-device AI setup first.';
      return;
    }
    if (scoutCheck) {
      status.textContent = 'Wait for the current check to finish or edit a criterion to cancel it.';
      return;
    }
    const input = goal.value.trim();
    if (!input || goal.value.length > 500) {
      status.textContent = 'Describe your goal in 1–500 characters first.';
      return;
    }
    const controller = new AbortController();
    const {signal} = controller;
    let session;
    function release() {
      clearTimeout(timer);
      start.disabled = serverStart.disabled = false;
      cancel.hidden = true;
      session?.destroy();
      session = null;
    }
    function stop(message = '') {
      controller.abort();
      release();
      review.hidden = true;
      review.replaceChildren();
      status.textContent = message;
      stopPlanner = null;
    }
    stopPlanner = stop;
    const timer = setTimeout(() => stop(`Planning timed out. ${manual}`), 20000);
    cancel.addEventListener('click', () => { stop(`Planning cancelled. ${manual}`); start.focus(); }, {signal});
    start.disabled = serverStart.disabled = true;
    cancel.hidden = false;
    status.textContent = 'Checking on-device AI… 20 second limit.';
    try {
      const model = globalThis.LanguageModel;
      const availability = await model?.availability(aiOptions);
      if (signal.aborted) return;
      if (availability !== 'available') {
        stop();
        if (availability === 'downloadable' || availability === 'downloading') offerSetup(availability === 'downloading');
        else status.textContent = `On-device AI is unavailable in this browser or on this device. ${manual}`;
        return;
      }
      status.textContent = 'Proposing phrases on this device… 20 second limit.';
      session = await model.create({...aiOptions, signal});
      if (signal.aborted) { session.destroy(); return; }
      const stream = session.promptStreaming(
        'Extract job search criteria from the following JSON string. Use only exact phrases copied from it. ' +
        'Required: role and must-haves. Preferred: nice-to-haves. Excluded: things to avoid. ' +
        'Return only JSON with required, preferred and excluded arrays. No advice or extra keys. Goal: ' +
        JSON.stringify(input), {signal, responseConstraint: planSchema});
      let text = '';
      for await (const chunk of stream) {
        if (signal.aborted) return;
        if (typeof chunk !== 'string' || text.length + chunk.length > 2048) throw new Error();
        text += chunk;
      }
      if (signal.aborted) return;
      const plan = validatePlan(text, input);
      release();
      showProposal(plan, 'On-device AI proposal');
    } catch {
      if (!signal.aborted) stop(`Could not produce a valid on-device proposal. ${manual}`);
    }
  });
}

export function openScoutFromSearch() {
  const terms = [S.company, ...S.q.trim().split(/\s+/), S.loc].filter(Boolean);
  switchView('scout');
  const form = document.getElementById('scoutCriteria');
  if (!terms.length || !form) return;
  const criteria = [...new Set(terms)].join(', ');
  if (criteria.length > 160) return toast('Shorten the search to 160 characters before using it in Scout.');
  form.elements[0].value = criteria;
  form.elements[1].value = form.elements[2].value = '';
  form.dispatchEvent(new Event('input'));
}

export function renderScoutForm(dock) {
  stopPlanner?.();
  stopSetup?.();
  let saved, raw;
  try {
    raw = localStorage.getItem(SCOUT_KEY);
    scoutBaselineRaw = raw;
    if (raw !== null) {
      saved = JSON.parse(raw);
      if (!saved || typeof saved.required !== 'string' || !scoutTerms(saved.required).length ||
          typeof saved.preferred !== 'string' || (saved.excluded !== undefined && typeof saved.excluded !== 'string') ||
          !Number.isFinite(saved.checked) || !Number.isFinite(new Date(saved.checked).getTime()) ||
          !Array.isArray(saved.ids) || !saved.ids.every(id => typeof id === 'string') ||
          (saved.observed !== undefined && !Number.isFinite(saved.observed))) throw new Error();
    }
  } catch {
    dock.innerHTML = `<p role="alert">Cannot read your scout. Browser data was not changed.</p>
      <button class="pill-btn" data-command="retry-dock">Retry storage</button>`;
    return;
  }
  dock.innerHTML = `
    <details class="scout-planner" open>
      <summary>Start with a goal (optional)</summary>
      <label for="plainGoal">What are you looking for?</label>
      <textarea id="plainGoal" class="notes-area" rows="2" maxlength="500" autocomplete="off" spellcheck="false" placeholder="I want an engineer role in Hyderabad. Prefer remote, but exclude internships."></textarea>
      <div role="group" aria-label="Add selected text to criteria">
        <span class="saved-search-note">Add selected words:</span>
        ${planFields.map(key => `<button class="text-action" data-add-phrase="${key}">+ ${key}</button>`).join('')}
      </div>
      <p class="saved-search-note">Or ask your browser’s ready on-device AI to suggest criteria from this text only. No cloud. Suggesting never downloads a model.</p>
      <button id="planGoal" class="pill-btn">Suggest criteria on device</button>
      <button id="cancelPlan" class="pill-btn" hidden>Cancel planning</button>
      <p id="planStatus" role="status" class="saved-search-note"></p>
      <div id="aiSetup" class="panel" hidden>
        <p class="saved-search-note"><strong>Optional setup.</strong> Your browser may download a model of several gigabytes and keep it on this device. Download size, storage and hardware requirements are set by your browser. Setup does not use your goal and does not suggest criteria. You can cancel. Entering phrases manually needs no download.</p>
        <button id="setupAi" class="pill-btn">Set up on-device AI</button>
        <button id="cancelSetup" class="pill-btn" hidden>Cancel setup</button>
        <progress id="setupProgress" max="1" hidden aria-label="On-device AI setup progress"></progress>
      </div>
      <div id="serverAi" hidden>
        <p id="serverAiNote" class="saved-search-note"></p>
        <button id="serverPlan" class="pill-btn" hidden>Suggest with server AI</button>
      </div>
      <div id="planReview" class="panel" hidden></div>
    </details>
    <form class="scout-form" id="scoutCriteria" autocomplete="off">
      <label>Required phrases<input required maxlength="160" spellcheck="false" placeholder="engineer, Hyderabad" value="${esc(saved?.required)}"></label>
      <label>Preferred phrases<input maxlength="160" spellcheck="false" placeholder="senior, remote" value="${esc(saved?.preferred)}"></label>
      <label>Excluded phrases<input maxlength="160" spellcheck="false" placeholder="intern, contract" value="${esc(saved?.excluded)}"></label>
      <button class="pill-btn primary">Save goal &amp; check</button>
    </form>
    <p class="saved-search-note">Separate phrases with commas. Require all, exclude any. Scout checks literal text, even within words, in title, company, location and department. Work modes need explicit labels, not inferred eligibility. Each preferred match adds one point. Ties favor recently indexed roles.</p>
    <p class="saved-search-note">Only the three phrase lists are saved as your goal, not the scratchpad. Check manually on return or use Workspace to watch for new matches. Changing criteria starts a new comparison. No automatic applications.</p>
    <p id="scoutStatus" role="status" class="listing-evidence">${saved ? `Last successful check: ${esc(new Date(saved.checked).toLocaleString())}` : 'Your first check sets a baseline.'}</p>
    ${saved ? '<button class="text-action" id="forgetScout">Forget goal and check history</button>' : ''}`;
  const form = dock.querySelector('form');
  setupPlanner(dock, form);
  const status = dock.querySelector('#scoutStatus');
  form.addEventListener('input', () => {
    invalidateScout();
    form.querySelector('button').disabled = false;
    status.textContent = 'Goal edited. Check again to see matches for these phrases.';
  });
  if (saved) dock.querySelector('#forgetScout').addEventListener('click', async () => {
    invalidateScout();
    try {
      await withBrowserLock(SCOUT_KEY, () => {
        if (!form.isConnected) return;
        if (localStorage.getItem(SCOUT_KEY) !== raw) {
          staleScout(status);
          return;
        }
        localStorage.removeItem(SCOUT_KEY);
        renderDock();
      });
    } catch {
      status.textContent = navigator.locks ? 'Could not remove this goal. Shared browser storage access is required.' : lockHelp;
    }
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    checkScout(form, saved, raw);
  });
}

const workModes = /^(remote|hybrid|onsite|work from home|wfh)$/;
const modeRegions = new Set(['us', 'usa', 'united states', 'india', 'uk', 'canada', 'europe', 'emea', 'apac',
  'latam', 'americas', 'global', 'worldwide', 'anywhere']);
const normalizeMode = text => text.toLowerCase().replace(/\bon[ -]?site\b/g, 'onsite');

// Explicit labels only: "Remote", "Remote (US)", "Remote US", "US-Remote", "IN-Remote-Hyderabad".
// Other mentions such as "Non-Remote" or "Remote Sensing" are unclear, not absent.
function workModeEvidence(text, term) {
  const value = normalizeMode(text || '');
  if (!new RegExp(`(?<![\\p{L}\\p{N}])${term}(?![\\p{L}\\p{N}])`, 'u').test(value)) return 'absent';
  const explicit = value.split(/[,/|;()[\]·]|\s[-–—:]\s/).some(part => {
    const segment = part.trim().replace(/\s+/g, ' ');
    if (segment === term) return true;
    const region = segment.match(new RegExp(`^${term}[ -]+(.+)$`))?.[1] || segment.match(new RegExp(`^(.+?)[ -]+${term}$`))?.[1];
    if (region && modeRegions.has(region)) return true;
    const pieces = segment.split('-').map(p => p.trim());
    return !/\s/.test(segment) && pieces.some((p, i) => i > 0 && p === term && !['non', 'not', 'no'].includes(pieces[i - 1]));
  });
  return explicit ? 'explicit' : 'unclear';
}

function rankScout(jobs, required, preferred, excluded, previous, observed) {
  const fields = {title:'Title', company_name:'Company', location:'Location', department:'Department'};
  const matches = [];
  for (const job of jobs) {
    const unclear = new Set();
    const evidence = term => {
      const mode = normalizeMode(term);
      const key = Object.keys(fields).find(k => {
        if (!workModes.test(mode)) return (job[k] || '').toLowerCase().includes(term);
        if (k !== 'location' && k !== 'title') return false;
        const result = workModeEvidence(job[k], mode);
        if (result === 'unclear') unclear.add(`${term} (${fields[k]}: ${job[k]})`);
        return result === 'explicit';
      });
      return key && `${fields[key]}: ${job[key]}`;
    };
    const must = required.map(evidence);
    if (!must.every(Boolean) || excluded.some(evidence)) continue;
    const hits = preferred.filter(evidence);
    const sources = [...new Set([...must, ...hits.map(evidence)])];
    const notFound = excluded.filter(term => ![...unclear].some(note => note.startsWith(`${term} (`)));
    const changed = !!previous && !previous.has(job.job_hash);
    // Keep Scout/RSS substring ranking, but don't recommend "Django" for a "go" preference.
    const grounded = term => workModes.test(normalizeMode(term)) ||
      Object.keys(fields).some(key => phraseGrounded(job[key] || '', term));
    const preferences = notFound.length === excluded.length && required.every(grounded) ? hits.filter(grounded) : null;
    matches.push({job, hits, preferences, sources, notFound, unclear: [...unclear], changed,
      newlyIndexed: changed && Date.parse(job.scout_first_seen_at) > observed});
  }
  return matches.sort((a,b) => b.hits.length - a.hits.length);
}

async function checkScout(form, saved, raw) {
  const [must, want, avoid, submit] = form.elements;
  const required = scoutTerms(must.value);
  const preferred = scoutTerms(want.value).filter(t => !required.includes(t));
  const excluded = scoutTerms(avoid.value);
  const status = document.getElementById('scoutStatus');
  if (stopSetup) {
    status.textContent = 'On-device AI setup is in progress. Finish or cancel it before checking.';
    return;
  }
  if (!required.length) {
    status.textContent = 'Enter at least one required phrase.';
    return;
  }
  if (excluded.some(t => required.includes(t) || preferred.includes(t))) {
    status.textContent = 'Remove conflicting phrases from your exclusions before checking.';
    return;
  }
  // Same limits as the server RSS feed, so every checked goal can be copied as a working feed link.
  if ([must, want, avoid].some(input => /[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]/.test(input.value))) {
    status.textContent = 'Remove control characters from your phrases before checking.';
    return;
  }
  if ([required, preferred, excluded].some(list => list.join(',').length > 160)) {
    status.textContent = 'Each phrase list must be 160 characters or fewer. Shorten it before checking.';
    return;
  }
  const goal = {required: required.join(', '), preferred: preferred.join(', '), excluded: excluded.join(', ')};
  const previous = saved && saved.required === goal.required && saved.preferred === goal.preferred && (saved.excluded ?? '') === goal.excluded
    ? new Set(saved.ids) : null;
  invalidateScout();
  submit.disabled = true;
  status.textContent = 'Checking indexed listings…';
  const controller = new AbortController();
  scoutCheck = controller;
  const current = () => form.isConnected && scoutCheck === controller;
  const timeout = setTimeout(() => controller.abort(), 20000);
  let run, observed, ids;
  try {
    const response = await fetch('/api/scout/snapshot', {signal: controller.signal, cache:'no-store'});
    if (!response.ok) throw new Error();
    const {total, items, observed_at} = await response.json();
    if (!current()) return;
    observed = Date.parse(observed_at);
    if (!Number.isFinite(observed) || !Number.isInteger(total) || total <= 0 ||
        !Array.isArray(items) || items.length !== Math.min(1000, total) ||
        items.some(job => ![job.job_hash, job.title, job.company_name, job.url].every(v => typeof v === 'string' && v.trim()) ||
            typeof job.scout_source_verified !== 'boolean' || isExampleJob(job)) ||
        new Set(items.map(j => j.job_hash)).size !== items.length) throw new Error();
    const eligible = items.filter(j => j.scout_source_verified);
    if (!eligible.length) throw new Error();
    const matches = rankScout(eligible, required, preferred, excluded, previous, saved?.observed);
    run = {matches, preferred, total, scanned: items.length, excluded: items.length - eligible.length,
      required, excludedTerms: excluded, since: previous ? saved.checked : null, limit: 20, onlyChanged: false};
    ids = matches.map(m => m.job.job_hash);
    for (const job of items) {
      if (previous?.has(job.job_hash) && !job.scout_source_verified) ids.push(job.job_hash);
    }
  } catch {
    if (!current()) return;
    scoutCheck = null;
    submit.disabled = false;
    status.textContent = 'Index unavailable or incomplete. Last check not advanced. Try again.';
    return;
  } finally {
    clearTimeout(timeout);
  }
  try {
    await withBrowserLock(SCOUT_KEY, () => {
      if (!current()) return;
      if (localStorage.getItem(SCOUT_KEY) !== raw) {
        staleScout(status);
        submit.disabled = false;
        return;
      }
      loadLocalTracker();
      localStorage.setItem(SCOUT_KEY, JSON.stringify({...goal, checked: Date.now(), observed, ids}));
      pingEvent('scout_check');
      scoutCheck = null;
      scoutRun = run;
      renderDock();
      renderScoutResults(document.getElementById('main'));
      document.getElementById('main').focus({preventScroll:true});
    });
  } catch {
    if (!current()) return;
    scoutCheck = null;
    submit.disabled = false;
    status.textContent = navigator.locks ? 'Goal and check could not be saved. Last check not advanced. Shared browser storage access is required.' : lockHelp;
  }
}

export function copyScoutFeed() {
  if (!scoutRun) return;
  // Compact commas keep the link within the server's 160-character limit for any checked goal.
  const params = new URLSearchParams({required: scoutRun.required.join(','), freshness: 'all'});
  if (scoutRun.preferred.length) params.set('preferred', scoutRun.preferred.join(','));
  if (scoutRun.excludedTerms.length) params.set('excluded', scoutRun.excludedTerms.join(','));
  copyText(`${publicBase}/api/scout/feed.xml?${params}`, 'Scout RSS link copied');
}

function canRecommend(job) {
  if (!job.title || !job.company_name || !(job.scout_source_verified || job.source_health_ok === 1)) return false;
  const tracked = S.mode === 'live_index' ? S.tracker[trackerKey(job)] : null;
  if (['APPLIED', 'SKIPPED'].includes(job.status) || tracked?.status === 'SKIPPED' || recordedApplication(tracked) ||
      isExampleJob(job) || job.source_retained || job.source_health_ok === 0 || job.scout_source_verified === false) return false;
  const {href, review} = listingLinks(job);
  return !!href && !review;
}

export function renderRelatedRoles(job) {
  if (!['jobs', 'scout'].includes(S.view) || isExampleJob(job) || !job.title) return '';
  const current = roleTerms(job);
  const title = job.title.trim().toLowerCase();
  const run = S.view === 'scout' ? scoutRun : null;
  const preferences = new Map(run?.matches.map(m => [m.job, m.preferences]));
  const identity = row => [row.company_name, row.title, row.location].join('\n').toLowerCase().replace(/\s+/g, ' ');
  const seen = new Set([identity(job)]), urls = new Set([job.url]);
  const choices = [];
  for (const row of S.loadedJobs.slice(0, 120)) {
    if (row.job_hash === job.job_hash || urls.has(row.url) || seen.has(identity(row)) || !canRecommend(row)) continue;
    if (run && !preferences.get(row)) continue;
    const terms = roleTerms(row);
    const shared = [...current].filter(term => terms.has(term));
    const sameTitle = /\s/.test(title) && row.title.trim().toLowerCase() === title;
    const extra = (preferences.get(row) || []).filter(term => !preferences.get(job)?.includes(term));
    if (!sameTitle && !shared.length && !extra.length) continue;
    seen.add(identity(row));
    urls.add(row.url);
    choices.push({row, shared, extra, sameTitle});
  }
  if (!choices.length) return '';
  choices.sort((a, b) => b.extra.length - a.extra.length || Number(b.sameTitle) - Number(a.sameTitle) || b.shared.length - a.shared.length);
  return `<section class="panel match-evidence related-roles" aria-label="Similar roles and alternatives">
    <h3 class="panel-title">Similar roles and alternatives</h3>
    <p>Up to three from the first 120 loaded results. ${run ? 'Additional Scout preferences first, then matching' : 'Ranked by matching'}
      titles and shared terms, not eligibility.</p>
    ${choices.slice(0, 3).map(({row, shared, extra, sameTitle}) => `<article>
      <button type="button" class="text-action" data-related-role="${esc(row.job_hash)}">${esc(row.title)} · ${esc(row.company_name)}</button>
      <div>${esc(displayLocation(row.location) || 'Location not listed')}</div>
      ${extra.length ? `<div>Also matches your preferences: ${esc(extra.join(', '))}</div>` : ''}
      ${sameTitle ? '<div>Same title</div>' : ''}
      ${shared.length ? `<div>In both roles: ${esc(shared.slice(0, 4).join(', '))}</div>` : ''}
    </article>`).join('')}
  </section>`;
}

export function renderScoutResults(main) {
  const run = scoutRun;
  main.innerHTML = '';
  S.loadedJobs = [];
  if (!run) return;
  const visible = run.matches.filter(m => getLocalStatus(trackerKey(m.job)) !== 'SKIPPED');
  const changed = visible.filter(m => m.changed);
  const indexed = changed.filter(m => m.newlyIndexed).length;
  const results = run.onlyChanged ? changed : visible;
  const page = results.slice(0, run.limit);
  S.loadedJobs = page.map(m => m.job);
  const picks = new Set(page.filter(m => m.preferences?.length && canRecommend(m.job))
    .sort((a, b) => b.preferences.length - a.preferences.length).slice(0, 3).map(m => m.job));
  main.innerHTML = `
    <p role="status"><b>${visible.length} visible matches</b> · ${run.since
      ? `${indexed} newly indexed · ${changed.length - indexed} other changes since ${esc(new Date(run.since).toLocaleString())}`
      : 'First check for this goal'}</p>
    <p class="saved-search-note">Reviewed ${run.scanned} of ${run.total} indexed roles; excluded ${run.excluded} with failed or unknown source checks. Missing feeds may not be represented. Newly indexed does not mean newly posted. Other changes include older matches entering or re-entering this window.</p>
    ${picks.size ? '<p class="saved-search-note">Up to three recommendations on this page match all your required phrases and the most preferred phrases as whole terms. These are your preferences, not employer requirements. Your resume does not affect Scout order.</p>' : ''}
    ${run.since ? `<button class="text-action" aria-pressed="${run.onlyChanged}" data-command="changes">${run.onlyChanged ? 'Show all matches' : `Changes only (${changed.length})`}</button>` : ''}
    ${W.enabled ? `<div class="panel" id="watchMatches">
      <p class="saved-search-note">Watch these criteria across the full index. Background checks are optional. Nothing from this browser is copied automatically.</p>
      ${W.authed ? '<button class="pill-btn primary" data-ws="save-scout-run">Save to workspace inbox</button>'
        : '<button class="pill-btn primary" data-ws="signin">Sign in to watch in your inbox</button>'}</div>` : ''}
    ${!results.length ? '<p class="listing-evidence">No visible matches in this selection. Try fewer required phrases or review hidden roles in Tracker.</p>' : ''}
    ${page.map(({job, hits, preferences, sources, notFound, unclear, changed, newlyIndexed}, i) => renderJobCard(job, null, `
      <div class="scout-proof">
        ${picks.has(job) ? `<strong class="scout-pick">Recommended for: ${esc(preferences.join(', '))}</strong><br>` : ''}
        <strong>#${i+1} ${newlyIndexed ? '· Newly indexed ' : changed ? '· Not in last matching window ' : ''}· All required matched: ${esc(run.required.join(', '))}</strong>
        ${run.preferred.length ? ` · ${hits.length}/${run.preferred.length} preferred${hits.length ? ': ' + esc(hits.join(', ')) : ''}` : ''}
        ${hits.length < run.preferred.length ? `<br>Preferred but not confirmed: ${esc(run.preferred.filter(t => !hits.includes(t)).join(', '))}` : ''}
        <br>${esc(sources.join(' · '))}
        ${notFound.length ? `<br>Not found in checked fields: ${esc(notFound.join(', '))}` : ''}
        ${unclear.length ? `<br>Unclear work-mode mention, not counted: ${esc(unclear.join(' · '))}. Check the employer listing.` : ''}
        <br><button class="text-action" data-command="prepare">Prepare application</button></div>`)).join('')}
    ${results.length > run.limit ? '<button class="pill-btn" data-command="more-matches">Show more matches</button>' : ''}
    <p class="saved-search-note">Monitor these criteria in any RSS reader. The feed URL contains your phrases, so the reader sends them to this server on each refresh. Ghostless does not store them. Matching uses the same text rules.</p>
    <button class="pill-btn" data-command="scout-feed">Copy RSS link for these criteria</button>`;
  if (run.undo) {
    const {jobHash, previous, version} = run.undo;
    const undo = document.createElement('button');
    undo.className = 'pill-btn';
    undo.textContent = 'Undo last tracker change';
    undo.addEventListener('click', () => markJobStatus(jobHash, previous, version));
    main.prepend(undo);
  }
}
