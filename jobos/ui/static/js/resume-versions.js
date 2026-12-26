import { esc } from './core.js';
import { lockHelp, withBrowserLock } from './storage.js';
import { posting } from './tracker-data.js';

// A named copy is never the active match. Keep links and copies in one atomic write.
const key = 'ghostless_resume_versions_v1';
const displayed = new WeakMap();
const changed = 'Versions changed in another tab. Review the latest choices and try again.';

function validName(name) {
  return typeof name === 'string' && name.length > 0 && name.length <= 64 &&
    name === name.trim() && !/[\x00-\x1f\x7f]/.test(name);
}

function readVersions() {
  let raw;
  try {
    raw = localStorage.getItem(key);
    const data = raw === null ? {version: 1, items: [], jobs: {}} : JSON.parse(raw);
    const ids = new Set(), names = new Set();
    if (data?.version !== 1 || !Array.isArray(data.items) ||
        !data.jobs || typeof data.jobs !== 'object' || Array.isArray(data.jobs)) throw new Error();
    for (const item of data.items) {
      if (typeof item?.id !== 'string' || !item.id.trim() || ids.has(item.id) ||
          !validName(item.name) || names.has(item.name.toLowerCase()) ||
          typeof item.text !== 'string' || !item.text.trim()) throw new Error();
      ids.add(item.id);
      names.add(item.name.toLowerCase());
    }
    if (Object.entries(data.jobs).some(([job, id]) => !job.trim() || !ids.has(id))) throw new Error();
    const {postings = {}} = data;
    if (!postings || typeof postings !== 'object' || Array.isArray(postings) || Object.entries(postings).some(
      ([identity, job]) => !identity || typeof job !== 'string' || !Object.hasOwn(data.jobs, job)
    )) throw new Error();
    return {raw, items: data.items, jobs: Object.assign(Object.create(null), data.jobs), postings};
  } catch {
    const error = raw === undefined
      ? 'Browser storage is unavailable. Allow site storage and retry. You can still edit, copy or print.'
      : 'Saved versions could not be read. Nothing was overwritten. Retry or delete all versions to start over.';
    return {raw, error, items: [], jobs: Object.create(null)};
  }
}

export function renderResumeVersionPicker(jobHash, url) {
  if (typeof jobHash !== 'string' || !jobHash.trim()) return '';
  return `<div class="ws-form" data-resume-picker="${esc(jobHash)}" data-resume-posting="${esc(posting(url)?.key)}" translate="no">
    <div class="ws-row">
      <label class="ws-field">Resume version for this job
        <select autocomplete="off" disabled><option value="">No link</option></select>
      </label>
      <button type="button" class="pill-btn" disabled>Link version</button>
    </div>
    <span class="saved-search-note">This browser only. Choose No link to unlink. Nothing is sent or applied.</span>
    <span class="saved-search-note" role="status"></span>
  </div>`;
}

// A public result and a later Chrome save have different hashes. Keep the original link owner.
function linkedJob(box, state) {
  const identity = box.dataset.resumePosting;
  return (identity && state.postings?.[identity]) || box.dataset.resumePicker;
}

export function renderResumeVersions() {
  return `<section class="panel ws-form" id="resumeVersions" aria-label="Local resume versions" translate="no">
    <strong>Saved versions</strong>
    <span class="saved-search-note">Save a separate copy of the editor text on this browser. Loading a copy only changes the editor. Clear Resume keeps these copies and their job links.</span>
    <div class="ws-row">
      <label class="ws-field">Version name
        <input type="text" maxlength="64" autocomplete="off" spellcheck="false">
      </label>
      <button type="button" class="pill-btn" data-version="save">Save new version</button>
    </div>
    <label class="ws-field">Saved version
      <select autocomplete="off" disabled></select>
    </label>
    <div class="card-actions" data-version-actions></div>
    <span class="saved-search-note" role="status"></span>
  </section>`;
}

function updateActions(box) {
  const select = box.querySelector('select');
  if (box.hasAttribute('data-resume-picker')) {
    const button = box.querySelector('button');
    button.textContent = select.value || !select.dataset.linked ? 'Link version' : 'Unlink version';
    button.disabled = select.disabled || select.value === select.dataset.linked;
    return;
  }
  for (const button of box.querySelectorAll('[data-version-actions] button')) {
    const action = button.dataset.version;
    const needsSelection = ['load', 'rename', 'delete'].includes(action);
    const needsLock = !['retry', 'load'].includes(action);
    button.disabled = (needsSelection && !select.value) || (needsLock && !navigator.locks);
  }
}

function paint(box, state, external = false) {
  const select = box.querySelector('select');
  const job = linkedJob(box, state);
  const oldId = select.value, oldName = select.selectedOptions[0]?.textContent;
  const id = job ? state.jobs[job] : oldId;
  const selected = state.items.find(item => item.id === id);
  const empty = state.items.length ? 'Choose a version' : 'No saved versions';
  select.replaceChildren(new Option(job ? 'No link' : empty, ''));
  for (const item of state.items) select.add(new Option(item.name, item.id));
  select.value = selected?.id || '';
  select.disabled = !state.items.length || (!!job && !navigator.locks);
  if (job) {
    select.dataset.linked = select.value;
  } else {
    const input = box.querySelector('input');
    if (external && oldId && oldName !== selected?.name) select.value = '';
    if (oldId && input.value === oldName) input.value = select.value ? selected.name : '';
    box.querySelector('[data-version="save"]').disabled = !!state.error || !navigator.locks;
    const actions = box.querySelector('[data-version-actions]');
    const buttons = state.error ? [['retry', 'Retry storage']] : state.items.length
      ? [['load', 'Load version'], ['rename', 'Rename version'], ['delete', 'Delete version']] : [];
    if (state.items.length || (state.error && state.raw !== undefined)) buttons.push(['erase', 'Delete all versions']);
    const html = buttons.map(([action, label]) =>
      `<button type="button" class="pill-btn${action === 'erase' ? ' danger' : ''}" data-version="${action}">${label}</button>`).join('');
    if (actions.innerHTML !== html) actions.innerHTML = html;
  }
  displayed.set(box, state.raw);
  updateActions(box);
  box.querySelector('[role=status]').textContent = state.error || (!navigator.locks ? lockHelp :
    external ? 'Versions refreshed from another tab.' :
    job && !state.items.length ? 'Save a version in Match Resume first.' : '');
}

function refresh(external = false) {
  const boxes = document.querySelectorAll('#resumeVersions, [data-resume-picker]');
  if (!boxes.length) return;
  const state = readVersions();
  for (const box of boxes) {
    if (displayed.has(box) && displayed.get(box) !== state.raw) paint(box, state, external);
  }
}

window.addEventListener('storage', event => {
  if (event.key === key || event.key === null) refresh(true);
});
window.addEventListener('pageshow', event => { if (event.persisted) refresh(true); });

async function commit(box, change) {
  if (box.hasAttribute('aria-busy')) return false;
  const status = box.querySelector('[role=status]');
  const expected = displayed.get(box);
  box.setAttribute('aria-busy', 'true');
  let error;
  try {
    error = await withBrowserLock(key, () => {
      if (!box.isConnected) return changed;
      const state = readVersions();
      if (state.error && (change || state.raw === undefined)) return state.error;
      // A storage event may not have reached this tab when the user pressed the button.
      if (state.raw !== expected) return changed;
      const warning = change?.(state);
      if (warning) return warning;
      if (!change || !state.items.length) localStorage.removeItem(key);
      else {
        const {items, jobs, postings} = state;
        for (const [identity, job] of Object.entries(postings)) {
          if (!Object.hasOwn(jobs, job)) delete postings[identity];
        }
        const library = {version: 1, items, jobs};
        if (Object.keys(postings).length) library.postings = postings;
        localStorage.setItem(key, JSON.stringify(library));
      }
      return '';
    });
  } catch {
    status.textContent = navigator.locks
      ? 'Not saved. Browser storage may be full or blocked. Previous versions and links were kept.'
      : lockHelp;
    return false;
  } finally {
    box.removeAttribute('aria-busy');
  }
  refresh();
  if (error) status.textContent = error;
  return error === '';
}

export function initResumeVersionPicker(root) {
  const selector = '[data-resume-picker]';
  const boxes = root.matches?.(selector) ? [root] : root.querySelectorAll(selector);
  if (!boxes.length) return;
  const state = readVersions();
  for (const box of boxes) {
    if (displayed.has(box)) {
      if (displayed.get(box) !== state.raw) paint(box, state, true);
      continue;
    }
    paint(box, state);
    const select = box.querySelector('select');
    box.addEventListener('click', event => event.stopPropagation());
    select.addEventListener('change', event => {
      event.stopPropagation();
      box.querySelector('[role=status]').textContent = '';
      updateActions(box);
    });
    box.querySelector('button').addEventListener('click', async () => {
      const identity = box.dataset.resumePosting, id = select.value;
      if (await commit(box, library => {
        if (id && !library.items.some(item => item.id === id)) return changed;
        const job = linkedJob(box, library);
        if (id) {
          library.jobs[job] = id;
          if (identity) library.postings[identity] = job;
        } else delete library.jobs[job];
      })) {
        box.querySelector('[role=status]').textContent = id ? 'Linked on this browser.' : 'Link removed.';
      }
    });
  }
}

export function initResumeVersions(root, replaceDraft) {
  const box = root.querySelector('#resumeVersions');
  const editor = root.querySelector('#resumeTextarea');
  const nameField = box.querySelector('input'), select = box.querySelector('select');
  const status = box.querySelector('[role=status]');
  paint(box, readVersions());
  initResumeVersionPicker(root);
  select.addEventListener('change', () => {
    nameField.value = select.value ? select.selectedOptions[0].textContent : '';
    status.textContent = !navigator.locks ? lockHelp :
      select.value ? 'To rename, edit the version name and choose Rename version.' : '';
    updateActions(box);
  });
  box.addEventListener('click', async event => {
    const action = event.target.closest('[data-version]')?.dataset.version;
    if (!action) return;
    if (action === 'retry') return refresh();
    if (action === 'erase') {
      if (confirm('Delete ALL saved versions and job links on this browser? The active match is separate.') &&
          await commit(box, null)) {
        status.textContent = 'All saved versions and links deleted.';
        nameField.focus();
      }
      return;
    }
    let id = select.value;
    if (action === 'load') {
      const state = readVersions();
      const item = state.items.find(item => item.id === id);
      if (state.raw !== displayed.get(box) || !item) {
        paint(box, state);
        status.textContent = state.error || changed;
      } else if (replaceDraft(item.text)) status.textContent = 'Loaded into the editor. Score to change your active match.';
      return;
    }
    const name = nameField.value.trim(), text = editor.value;
    if (action === 'save' && !text.trim()) {
      status.textContent = 'Add resume text before saving a version.';
      editor.focus();
      return;
    }
    if (action !== 'delete' && !validName(name)) {
      status.textContent = 'Enter a version name of 1 to 64 characters.';
      nameField.focus();
      return;
    }
    if (action === 'delete' && !confirm('Delete this version and all its job links? The active match is separate.')) return;
    const saved = await commit(box, ({items, jobs}) => {
      const index = items.findIndex(item => item.id === id);
      if (action !== 'save' && index < 0) return changed;
      if (action === 'delete') {
        items.splice(index, 1);
        for (const job of Object.keys(jobs)) if (jobs[job] === id) delete jobs[job];
        return;
      }
      if (items.some(item => item.name.toLowerCase() === name.toLowerCase() &&
          (action === 'save' || item.id !== id))) return 'Choose a different version name.';
      if (action === 'save') {
        id = crypto.randomUUID();
        items.unshift({id, name, text});
      } else items[index].name = name;
    });
    if (!saved) return;
    select.value = action === 'delete' ? '' : id;
    updateActions(box);
    status.textContent = {save: 'Version saved on this browser.', rename: 'Version renamed.', delete: 'Version and links deleted.'}[action];
    (select.disabled ? nameField : select).focus();
  });
}
