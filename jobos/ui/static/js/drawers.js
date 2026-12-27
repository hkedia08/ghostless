import { ICON, LS_KEYS, S, esc, toast } from './core.js';
import { parseResumeFileClientSide, renderRankExplanation, roleFields, setResumeText } from './resume-matcher.js';
import { initResumeVersions, renderResumeVersionPicker, renderResumeVersions } from './resume-versions.js';
import { renderRoleEvidence, updateGapCheck } from './role-evidence.js';
import {
  displayLocation, earlierListing, employerContext, freshnessBadge, freshnessExplanation, isExampleJob, listingLinks,
  observationHistory, recruiterUrl, referrerUrl, salaryLabel, sourceCheckExplanation, sourceCheckNote
} from './feeds-metrics.js';
import { renderRelatedRoles, scoutTerms } from './career-scout.js';
import { getLocalNotes, getLocalStatus, lockHelp, savedComparison, trackerKey, updateLocalTracker, withBrowserLock } from './storage.js';
import { setGuestStatus, statusVersion } from './job-actions.js';
import { renderDock, renderHero, switchView } from './search-ui.js';
import { renderMain, renderTrackingControls } from './results.js';
import { listingTimeline } from './timeline.js';
import { duplicatePosting } from './tracker-data.js';
import { trackedStageButton } from './tracker.js';

/* ---- Slide-over Drawers ---- */
let sheetReturnFocus = null;
let sheetRole = null;
export function openSheet(title, sub, html, trigger, role = null) {
  const sheet = document.getElementById('sheet');
  sheetRole = role;
  if (!sheet.classList.contains('open')) {
    // A tap in WebKit need not focus the button that opened the drawer.
    const opener = trigger ?? document.activeElement;
    sheetReturnFocus = opener?.closest('#toolbox') ? document.querySelector('#toolbox > summary') : opener;
  }
  document.getElementById('s-title').textContent = title;
  document.getElementById('s-sub').textContent = sub;
  document.getElementById('s-body').innerHTML = html;
  document.getElementById('backdrop').classList.add('open');
  sheet.inert = false;
  sheet.removeAttribute('aria-hidden');
  sheet.classList.add('open');
  sheet.querySelector('[aria-label="Close drawer"]').focus({ preventScroll: true });
  document.querySelectorAll('header.nav, main, .skip-link').forEach(el => { el.inert = true; });
  document.getElementById('toolbox').open = false;
  document.body.style.overflow = 'hidden';
}
export function closeSheet() {
  const sheet = document.getElementById('sheet');
  if (!sheet.classList.contains('open')) return;
  document.getElementById('backdrop').classList.remove('open');
  sheet.classList.remove('open');
  document.querySelectorAll('header.nav, main, .skip-link').forEach(el => { el.inert = false; });
  document.body.style.overflow = '';
  const target = sheetReturnFocus?.isConnected && sheetReturnFocus.getClientRects().length
    ? sheetReturnFocus : document.getElementById(sheetReturnFocus?.id) || document.querySelector('#toolbox > summary');
  target.focus({ preventScroll: true });
  sheet.inert = true;
  sheet.setAttribute('aria-hidden', 'true');
  if (document.getElementById('prepDraft')) document.getElementById('s-body').replaceChildren();
  sheetReturnFocus = null;
  sheetRole = null;
}

export function openPrep(jobHash) {
  const job = S.loadedJobs.find(j => j.job_hash === jobHash) || S.tracker[jobHash]?.job;
  if (!job) return toast('This role is no longer in the loaded results.');
  const {href, review} = listingLinks(job);
  const example = isExampleJob(job);
  const location = displayLocation(job.location);
  const draft = example ? '' : `Hi, I’m interested in the ${job.title} role at ${job.company_name}${location ? ` (${location})` : ''}. ` +
    `Is it still open, and which skills matter most to the team?\n\n` +
    `If you think it could be a fit, would you be comfortable referring me? Thank you!` +
    (href && !review ? `\n${job.url}` : '');
  openSheet('Prepare application', `${job.title} · ${job.company_name}`, `
    <div class="panel prep-panel">
      <div class="panel-title">Listing evidence</div>
      <p>${esc(location || 'Location not listed')} · ${example ? 'Illustrative example only' : esc(sourceCheckExplanation(job))}</p>
      ${renderRankExplanation(job)}
      <label for="prepDescription">Paste job description (optional)</label>
      <textarea id="prepDescription" class="notes-area" rows="3" maxlength="12000" autocomplete="off" spellcheck="false"
        aria-describedby="prepPrivacy" placeholder="Paste text from the employer listing, not a URL"></textarea>
      <p id="prepPrivacy">Up to 12,000 characters. Replaces the snippet here only, not in results or the draft.
        Text and self-checks stay in this drawer and clear on close.</p>
      <span role="status" class="sr-only" id="prepSource"></span>
      <div id="prepEvidence">${renderRoleEvidence(job, {prepare: true})}</div>
      <label for="prepSkills">Your skills (comma-separated, optional)</label>
      <textarea id="prepSkills" class="notes-area" maxlength="400" rows="2" autocomplete="off" spellcheck="false" placeholder="Python, Go, Kubernetes"></textarea>
      <div id="skillEvidence" role="status"></div>
    </div>
    <div class="panel prep-panel" ${example ? 'hidden' : ''}>
      <label for="prepDraft">Referral draft · editable template</label>
      <p id="draftNote">Check the listing and optionally add one specific, true example from your experience.
        No resume or pasted text is added. Review before copying. Nothing is sent. Closing clears the draft.</p>
      <textarea id="prepDraft" aria-describedby="draftNote" class="notes-area" rows="9" autocomplete="off" spellcheck="false">${esc(draft)}</textarea>
      <button id="copyPrep" type="button" class="pill-btn">Copy draft</button>
    </div>`, undefined, job);
  document.getElementById('s-body').scrollTop = 0;
  const description = document.getElementById('prepDescription');
  const comparison = document.getElementById('prepEvidence');
  const skills = document.getElementById('prepSkills');
  const evidence = document.getElementById('skillEvidence');
  function compareSkills() {
    const fields = roleFields(job, description.value.trim() || job.description_snippet);
    const found = [], absent = [];
    for (const term of scoutTerms(skills.value)) {
      const literal = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const pattern = new RegExp(`(^|[^\\p{L}\\p{N}+#.])${literal}($|[^\\p{L}\\p{N}+#])`, 'iu');
      (fields.some(text => pattern.test(text)) ? found : absent).push(term);
    }
    evidence.innerHTML = found.length || absent.length
      ? `<p>Your skills mentioned literally: ${esc(found.join(', ') || 'None')}</p>
         <p>Not evidenced in available text: ${esc(absent.join(', ') || 'None')}</p>
         ${found.length ? `<p>If you used ${esc(found[0])}, describe a project where you used it and your contribution.</p>` : ''}` : '';
  }
  skills.addEventListener('input', compareSkills);
  comparison.addEventListener('input', updateGapCheck);
  description.addEventListener('input', () => {
    const pasted = description.value.trim();
    comparison.innerHTML = renderRoleEvidence(job, {pasted, prepare: true});
    compareSkills();
    document.getElementById('prepSource').textContent = pasted
      ? 'Comparison uses your pasted text. Self-checks reset.' : 'Comparison uses the original listing.';
  });
  document.getElementById('copyPrep').addEventListener('click', () =>
    copyText(document.getElementById('prepDraft').value, 'Draft copied'));
}

export function openJobDetail(jobHash, trigger, guestRow = null) {
  const j = S.loadedJobs.find(x => x.job_hash === jobHash) || (S.tracker[jobHash] && S.tracker[jobHash].job);
  if (!j) return;
  const localKey = trackerKey(j);
  const linked = localKey !== jobHash;
  const notes = linked ? '' : getLocalNotes(jobHash);
  const {href, reference, fallback, review, label} = listingLinks(j);
  const prior = earlierListing(j);
  const example = isExampleJob(j);
  const note = sourceCheckNote(j, true);
  const caution = !example && !review && !!(note || fallback);
  const tone = example ? 'example' : review ? 'review' : caution ? 'caution' : 'direct';
  const [statusTitle, statusDetail] = {
    example: ['Example only', 'Not a confirmed opening'],
    review: ['Review before applying', note || 'Job-specific link unavailable'],
    caution: ['Confirm availability', note || 'Match the employer’s job ID before applying'],
    direct: ['Employer listing link', 'From the employer’s ATS feed']
  }[tone];
  const newTab = '<span class="sr-only"> (opens in a new tab)</span>';
  const original = review && href ? `<a class="pill-btn" href="${href}" target="_blank" rel="noopener noreferrer" data-event="apply">${label} ${ICON.ext}${newTab}</a>` : '';
  const direct = !review && href ? `<a class="pill-btn primary" href="${href}" target="_blank" rel="noopener noreferrer" data-event="apply">Direct ATS Apply ${ICON.ext}${newTab}</a>` : '';
  const dm = `Hi! I saw the ${j.title} opening at ${j.company_name}${j.location ? ` (${j.location})` : ''}. Would you be open to a referral? ${j.url}`;

  const html = `
    <div class="evidence-receipt">
    <div class="receipt-meta">
      ${freshnessBadge(j)}
      ${salaryLabel(j, true)}
      ${S.view !== 'tracker' && j.work_mode ? `<span class="tag t-neutral">${esc(j.work_mode)}</span>` : '<span class="tag t-neutral">Work mode unverified</span>'}
      <span class="tag t-neutral">${esc(j.ats_type || 'ats')}</span>
    </div>
    ${employerContext(j)}
    <p class="receipt-status" data-tone="${tone}">
      <span class="receipt-kicker">Source status</span>
      <strong>${statusTitle}</strong>
      <span>${esc(statusDetail)}</span>
    </p>
    ${linked ? trackedStageButton(localKey, true) : guestRow ?
      `<button type="button" class="pill-btn" id="sheetSave">${ICON.bookmark}<span></span></button>` : ''}

    <div class="panel receipt-route">
      <div class="panel-title">${review || caution ? 'Find this role' : 'Employer route'}</div>
      ${example ? '<p class="saved-search-note">Example only, not an available application.</p>' : `
      ${reference ? `<p class="listing-evidence">Posting reference: <strong>${esc(reference)}</strong></p>` : ''}
      ${review || caution ? `<p class="listing-evidence">${review ? esc(sourceCheckNote(j)) : ''} ${!href ? 'Job-specific link unavailable.' : ''}
        If the link fails or shows another job, search by title and location. Match the employer’s job ID before applying.</p>` : ''}
      <div class="card-actions">${direct}${fallback}${original}</div>`}
    </div>

    <div class="panel receipt-dates">
      ${example ? `<p class="listing-evidence">${esc(freshnessExplanation(j))}</p>` : `
        ${listingTimeline(j, !prior)}
        ${savedComparison(j)}${observationHistory(j)}`}
      ${href && j.ats_type !== 'workday' ? `<form class="check-form" method="post"><input type="hidden" name="url" value="${esc(j.url)}">
        <button class="pill-btn" type="submit">Receipt Card</button><span role="status"></span></form>` : ''}
    </div>

    <section class="panel" aria-label="Match and prepare">
      <h3 class="panel-title">Match and prepare · on this browser</h3>
      ${renderRankExplanation(j)}
      <p class="listing-evidence" data-no-resume ${S.resumeText ? 'hidden' : ''}>No resume needed to apply. Compare keywords privately or paste a full description in Prepare.</p>
      ${renderRoleEvidence(j)}
      <div class="card-actions">
        <span data-no-resume ${S.resumeText ? 'hidden' : ''}><button type="button" class="pill-btn" data-command="resume" data-resume-job="${esc(localKey)}">Match Resume</button></span>
        <button type="button" class="pill-btn" id="prepareFromDetail">Prepare application</button>
        ${example ? '' : '<button type="button" class="pill-btn" id="draftFromDetail">Draft referral</button>'}
      </div>
    </section>
    ${renderRelatedRoles(j)}

    ${example ? '' : `<div class="panel">
      <div class="panel-title">Warm Referral</div>
      <div class="card-actions">
        <a class="pill-btn" href="${esc(referrerUrl(j.company_name, j.location))}" target="_blank" rel="noopener noreferrer" data-event="referral_click">${ICON.users} Find Engineers ${ICON.ext}</a>
        <a class="pill-btn" href="${esc(recruiterUrl(j.company_name))}" target="_blank" rel="noopener noreferrer" data-event="referral_click">Recruiters &amp; EMs ${ICON.ext}</a>
        <button class="pill-btn" data-dm="${esc(dm)}">${ICON.copy} Copy DM</button>
      </div>
    </div>`}

    ${linked ? '<p class="saved-search-note">Edit notes on the existing role in Tracker.</p>' : `<div class="panel">
      <label class="panel-title" for="jobNotes">Private browser notes</label>
      <textarea id="jobNotes" class="notes-area" aria-describedby="jobNotesStatus" rows="3" placeholder="Referral contact, interview prep, compensation notes (saved only in your browser)…">${esc(notes)}</textarea>
      <p class="saved-search-note" id="jobNotesStatus" role="status"></p>
    </div>`}
    </div>
  `;
  openSheet(j.title, `${j.company_name} · ${displayLocation(j.location) || 'Global'}`, html, trigger, j);
  document.getElementById('s-body').scrollTop = 0;
  document.getElementById('prepareFromDetail').addEventListener('click', () => openPrep(jobHash));
  document.getElementById('draftFromDetail')?.addEventListener('click', () => {
    openPrep(jobHash);
    document.getElementById('prepDraft')?.focus();
  });
  document.querySelectorAll('#s-body [data-related-role]').forEach(button => {
    button.addEventListener('click', () => {
      const hash = button.dataset.relatedRole;
      const related = S.loadedJobs.find(row => row.job_hash === hash);
      if (!related || getLocalStatus(trackerKey(related)) === 'SKIPPED') {
        return toast('This role is no longer in the visible results.');
      }
      const row = guestRow && document.querySelector(`.opening-list [data-job="${CSS.escape(hash)}"]`);
      openJobDetail(hash, button, row);
    });
  });
  if (linked) return;
  const editor = document.getElementById('jobNotes');
  const noteStatus = document.getElementById('jobNotesStatus');
  const noteVersion = entry => entry?.noteVersion || entry?.notes || '';
  let version = noteVersion(S.tracker[jobHash]);
  let pending = Promise.resolve();
  let conflict = false;
  const save = document.getElementById('sheetSave');
  let expected = statusVersion(S.tracker[jobHash]);
  function syncSave() {
    if (!save) return;
    const status = getLocalStatus(jobHash);
    expected = statusVersion(S.tracker[jobHash]);
    // Another tab can replace Save with a stage (or vice versa). Keep the opener and draft mounted.
    if (guestRow.dataset.trackerVersion !== expected) {
      const actions = guestRow.querySelector('.card-actions');
      if (actions) {
        actions.querySelectorAll('[data-action=save], [data-tracked-role], .job-more').forEach(el => el.remove());
        actions.insertAdjacentHTML('beforeend', renderTrackingControls(j));
      }
      guestRow.dataset.trackerVersion = expected;
    }
    if (status !== 'NEW' && status !== 'SAVED') {
      if (document.activeElement === save) document.querySelector('#sheet [data-command=close]').focus();
      save.remove();
      return;
    }
    const saved = status === 'SAVED';
    save.setAttribute('aria-pressed', String(saved));
    save.classList.toggle('matched', saved);
    save.title = saved ? 'Remove from Saved' : 'Save on this browser';
    save.querySelector('span').textContent = saved ? 'Saved locally' : 'Save to Tracker';
  }
  syncSave();
  save?.addEventListener('click', () => {
    if (save.getAttribute('aria-busy') === 'true') return;
    const status = save.getAttribute('aria-pressed') === 'true' ? 'NEW' : 'SAVED';
    save.setAttribute('aria-busy', 'true');
    pending = pending.then(async () => {
      if (await setGuestStatus(jobHash, status, {job: j, expected})) syncSave();
    }).finally(() => save.removeAttribute('aria-busy'));
  });
  editor.addEventListener('input', () => {
    const text = editor.value;
    pending = pending.then(async () => {
      if (conflict) return;
      let duplicate = false;
      const saved = await updateLocalTracker(jobHash, (entry, tracker) => {
        if ((!entry || entry.status === 'NEW') && duplicatePosting(tracker, j)) {
          duplicate = true;
          return null;
        }
        if (noteVersion(entry) !== version) {
          conflict = true;
          return null;
        }
        return { status: 'SAVED', job: j, ...entry, notes: text, noteVersion: crypto.randomUUID(), updatedAt: Date.now() };
      });
      if (duplicate) {
        noteStatus.textContent = 'Duplicate posting. This draft was not saved. Edit the existing role in Tracker.';
      } else if (saved) {
        version = saved.noteVersion;
        syncSave();
        noteStatus.textContent = 'Note saved.';
      } else {
        noteStatus.textContent = conflict
          ? 'Note changed in another tab. This draft was not saved. Copy it before closing and reopening the drawer to see the latest note.'
          : navigator.locks ? 'Note not saved. Edit again to retry.' : `Note not saved. ${lockHelp}`;
      }
    });
  });
}

export async function copyText(str, msg) {
  try { await navigator.clipboard.writeText(str); toast(msg); }
  catch { toast('Copy failed — select manually'); }
}

let resumeOperation = 0;

export function openResumeDrawer(trigger) {
  const fromJob = trigger?.closest('.evidence-receipt') ? sheetReturnFocus : trigger;
  const jobHash = trigger?.closest('[data-resume-job]')?.dataset.resumeJob ||
    fromJob?.closest('article[data-job]')?.dataset.job;
  const job = jobHash && (S.loadedJobs.find(item => item.job_hash === jobHash) || S.tracker[jobHash]?.job);
  const html = `
    <div class="privacy-banner">
      ${ICON.shield}
      <span>Never uploaded. Choosing a file or scoring saves the active text in this browser until cleared. Anyone using this browser profile can read it.</span>
    </div>

    <button class="dropzone" id="resumeDropzone" type="button" data-command="choose-file" aria-describedby="resumeFileError">
      <span class="dropzone-title">Drop or choose a resume to score and save locally</span>
      <span class="dropzone-sub">Selectable PDF up to 5 MB, TXT or Markdown · only the text is kept</span>
    </button>
    <input id="resumeFileInput" type="file" accept=".pdf,.txt,.md" hidden />
    <div id="resumeFileError" class="saved-search-note" hidden></div>

    <details id="resumeBuilder" class="saved-searches" translate="no">
      <summary>Build a resume draft</summary>
    </details>
    <div>
      <label class="panel-title" for="resumeTextarea">Resume text · paste or edit</label>
      <textarea id="resumeTextarea" class="resume-area" rows="8" autocomplete="off" spellcheck="false" translate="no"
        aria-describedby="resumeHint resumeFileError" placeholder="Paste your resume or build a draft above."></textarea>
      <span id="resumeHint" class="saved-search-note">Closing discards unsaved edits and builder fields. Copy and print use only the text above.</span>
      <div id="resumeActiveStatus" class="saved-search-note" role="status"></div>
    </div>
    <div class="card-actions">
      <button type="button" class="pill-btn" id="copyResume">Copy resume</button>
      <button type="button" class="pill-btn" id="printResume">Print resume</button>
    </div>
    <div class="card-actions" style="justify-content:space-between">
      <button class="pill-btn" data-command="clear-resume">Clear Resume</button>
      <button class="pill-btn primary" data-command="apply-resume">Score &amp; Rank Jobs Locally</button>
    </div>

    ${renderResumeVersions()}
    ${jobHash ? `<div class="panel ws-form prep-panel">
      ${job ? `<strong>${esc(job.title)} · ${esc(job.company_name)}</strong>` : ''}
      ${renderResumeVersionPicker(jobHash, job && !isExampleJob(job) ? job.url : null)}</div>` : ''}
    <div id="resumeSkills" class="panel" hidden></div>
  `;
  openSheet('Find your keyword matches', 'Optional resume matching · never uploaded or shared', html, trigger);

  const root = document.getElementById('s-body');
  const editor = document.getElementById('resumeTextarea');
  root.scrollTop = 0;
  editor.value = S.resumeText;
  editor.addEventListener('input', () => { resumeOperation++; showFileError(''); });
  initResumeVersions(root, text => replaceDraft(editor, text));
  initResumeBuilder(editor);
  renderResumeSkills();
  document.getElementById('copyResume').addEventListener('click', () => {
    if (!editor.value.trim()) return toast('Add resume text first.');
    copyText(editor.value, 'Resume copied to your clipboard');
  });
  document.getElementById('printResume').addEventListener('click', () => printResume(editor.value));

  // The shared sheet normally keeps its contents mounted when closed.
  const sheet = document.getElementById('sheet');
  const discard = new MutationObserver(() => {
    if (editor.isConnected && !sheet.inert) return;
    discard.disconnect();
    if (editor.isConnected) root.replaceChildren();
  });
  discard.observe(sheet, {attributes: true, attributeFilter: ['aria-hidden']});
  discard.observe(root, {childList: true});

  const dz = document.getElementById('resumeDropzone');
  dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('drag'); });
  dz.addEventListener('dragleave', () => dz.classList.remove('drag'));
  dz.addEventListener('drop', e => {
    e.preventDefault();
    dz.classList.remove('drag');
    handleResumeFile(e.dataTransfer.files[0]);
  });
}

function initResumeBuilder(editor) {
  const builder = document.getElementById('resumeBuilder');
  const sections = ['Name and contact', 'Summary', 'Experience or projects', 'Skills', 'Education'];
  builder.addEventListener('toggle', () => {
    if (!builder.open || builder.querySelector('input')) return;
    builder.insertAdjacentHTML('beforeend', `<div class="ws-form">
      <span class="saved-search-note">All fields are optional. Include only facts you can support. Empty sections are omitted.</span>
      ${sections.map((label, i) => `<label class="ws-field">${label}
        ${i === 1 || i === 2 ? '<textarea rows="3" autocomplete="off" spellcheck="false"></textarea>'
          : '<input type="text" autocomplete="off" spellcheck="false">'}
      </label>`).join('')}
      <div class="card-actions">
        <button type="button" class="pill-btn" id="useDraft">Use draft in editor</button>
        <button type="button" class="pill-btn" id="resetDraft">Clear fields</button>
      </div>
    </div>`);
    const fields = [...builder.querySelectorAll('input, textarea')];
    document.getElementById('resetDraft').addEventListener('click', () => {
      fields.forEach(field => { field.value = ''; });
      fields[0].focus();
    });
    document.getElementById('useDraft').addEventListener('click', () => {
      const text = fields.map((field, i) => {
        const value = field.value.trim();
        return i && value ? `${sections[i]}\n${value}` : value;
      }).filter(Boolean).join('\n\n');
      if (!text) return toast('Enter at least one detail to build a draft.');
      if (replaceDraft(editor, text)) builder.open = false;
    });
  });
}

function editedDraft(editor) {
  return editor.value.trim() !== S.resumeText.replace(/\r\n?/g, '\n');
}

function replaceDraft(editor, text) {
  if (editor.value.trim() && editedDraft(editor) && editor.value !== text &&
      !confirm('Replace your edited resume text? Unsaved edits will be lost.')) return false;
  resumeOperation++;
  showFileError('');
  editor.value = text;
  editor.focus();
  return true;
}

function printResume(text) {
  if (!text.trim()) return toast('Add resume text first.');
  const preview = window.open('about:blank', '_blank');
  if (!preview) return toast('Print preview blocked. Allow pop-ups or copy the resume text.');
  preview.opener = null;
  preview.document.title = 'Resume';
  const output = preview.document.createElement('pre');
  output.translate = false;
  output.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;font:11pt/1.5 system-ui,sans-serif';
  output.textContent = text;
  preview.document.body.replaceChildren(output);
  preview.addEventListener('afterprint', () => preview.close(), {once: true});
  preview.print();
}

function renderResumeSkills() {
  const panel = document.getElementById('resumeSkills');
  if (!panel) return;
  panel.hidden = !S.resumeSkills.size;
  panel.innerHTML = `<div class="panel-title">Detected Skills (${S.resumeSkills.size}) · active match</div>
    <div class="match-row" style="margin-top:0">
      ${Array.from(S.resumeSkills).slice(0, 24).map(s => `<span class="tag t-skill-hit">${esc(s)}</span>`).join('')}
    </div>`;
}

function refreshResumeView() {
  if (S.view === 'scout') {
    // Scout's goal and phrase fields are drafts, not derived from the resume.
    renderHero();
  } else if (S.view === 'jobs' || (S.view === 'tracker' && S.mode !== 'live_index')) {
    renderDock();
    renderMain();
  }
}

function syncActiveResume() {
  let stored;
  try { stored = (localStorage.getItem(LS_KEYS.resume) || '').trim(); }
  catch {
    toast('Stored resume could not be read. Allow site storage and try again.');
    return false;
  }
  if (stored === S.resumeText) return true;
  const editor = document.getElementById('resumeTextarea');
  if (editor) {
    const edited = editedDraft(editor);
    if (!edited) editor.value = stored;
    document.getElementById('resumeActiveStatus').textContent =
      `Active resume ${stored ? 'changed' : 'cleared'} in another tab.` +
      (edited ? ' Your edits are still here. Scoring will save them as the active text.' : '');
  }
  setResumeText(stored, {persist: false, silent: true});
  renderResumeSkills();
  const comparison = document.querySelector('#s-body [data-resume-comparison]');
  if (sheetRole && comparison) {
    // The old page rank is invalid. Refresh only the comparison, not the draft or self-checks.
    document.querySelector('#s-body .match-rank')?.remove();
    const pasted = document.getElementById('prepDescription')?.value;
    comparison.innerHTML = renderRoleEvidence(sheetRole, {pasted, comparisonOnly: true});
    document.querySelectorAll('#s-body [data-no-resume]').forEach(el => { el.hidden = !!stored; });
  }
  refreshResumeView();
  if (!editor) toast(stored ? 'Active resume changed in another tab.' : 'Active resume cleared in another tab.');
  return false;
}

window.addEventListener('storage', event => {
  if (event.key === LS_KEYS.resume || event.key === null) {
    resumeOperation++;
    syncActiveResume();
  }
});
window.addEventListener('pagehide', () => { if (document.getElementById('resumeTextarea')) closeSheet(); });
window.addEventListener('pageshow', event => { if (event.persisted) syncActiveResume(); });

async function storeActiveResume(editor, text, operation) {
  const save = () => {
    if (operation !== resumeOperation || (editor && !editor.closest('#sheet.open')) || !syncActiveResume()) return false;
    if (!setResumeText(text, {silent: true})) return false;
    if (text) S.sort = 'match';
    return true;
  };
  // Keep the original single-key file/text flow available without Web Locks.
  if (!navigator.locks) return save();
  try { return await withBrowserLock(LS_KEYS.resume, save); }
  catch {
    toast('Resume storage could not be changed. Previous browser data was kept.');
    return false;
  }
}

function showFileError(message) {
  const error = document.getElementById('resumeFileError');
  error.hidden = !message;
  error.textContent = message && S.resumeText ? `${message} Your previous match is unchanged.` : message;
  if (message) toast(message);
}

export async function handleResumeFile(file) {
  const editor = document.getElementById('resumeTextarea');
  if (!file || !editor) return;
  const operation = ++resumeOperation;
  document.getElementById('resumeFileInput').value = '';
  showFileError('');
  let text;
  try {
    toast('Reading resume locally…');
    text = await parseResumeFileClientSide(file);
  } catch (error) {
    if (operation === resumeOperation && editor.isConnected) {
      showFileError(error instanceof DOMException ? 'Could not open this file. Paste your resume text instead.' : error.message);
    }
    return;
  }
  if (operation !== resumeOperation || !editor.closest('#sheet.open')) return;
  if (!text.trim()) return showFileError('No text found. Paste your resume text below instead.');
  if (!replaceDraft(editor, text) || !await storeActiveResume(editor, text, resumeOperation)) return;
  if (editor.isConnected) document.getElementById('resumeActiveStatus').textContent = '';
  renderResumeSkills();
  toast(`Matched ${S.resumeSkills.size} skills locally — zero server upload`);
  refreshResumeView();
}

export async function applyResumeFromDrawer() {
  const ta = document.getElementById('resumeTextarea');
  const txt = ta ? ta.value.trim() : '';
  if (!txt) {
    toast('Paste resume text or drop a file first');
    return;
  }
  if (!await storeActiveResume(ta, txt, ++resumeOperation)) return;
  closeSheet();
  toast(`Resume scored locally (${S.resumeSkills.size} skills detected) — sorted by Best Match`);
  if (S.view !== 'jobs') switchView('jobs');
  else { renderDock(); renderMain(); }
}

export async function clearResume() {
  const ta = document.getElementById('resumeTextarea');
  if (!await storeActiveResume(ta, '', ++resumeOperation)) return;
  if (ta) ta.value = '';
  toast('Active resume cleared. Named versions are separate.');
  refreshResumeView();
  closeSheet();
}
