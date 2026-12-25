import { ICON, S, esc, toast } from './core.js';
import { computeMatchesForJobs, extractSkills, parseResumeFileClientSide, setResumeText } from './resume-matcher.js';
import {
  displayLocation, earlierListing, freshnessBadge, freshnessExplanation, hasAtsDate, isExampleJob, listingAge, listingLinks,
  observationHistory, recruiterUrl, referrerUrl, salaryLabel, sourceCheckExplanation, sourceCheckNote
} from './feeds-metrics.js';
import { scoutTerms } from './career-scout.js';
import { getLocalNotes, getLocalStatus, lockHelp, updateLocalTracker } from './storage.js';
import { setGuestStatus, statusVersion } from './job-actions.js';
import { renderDock, switchView } from './search-ui.js';
import { renderMain, saveButton } from './results.js';
import { atsTime, listingTimeline } from './timeline.js';

/* ---- Slide-over Drawers ---- */
let sheetReturnFocus = null;
export function openSheet(title, sub, html, trigger) {
  const sheet = document.getElementById('sheet');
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
}

export function openPrep(jobHash) {
  const job = S.loadedJobs.find(j => j.job_hash === jobHash);
  if (!job) return;
  const fields = [job.title, job.department, job.description_snippet].filter(Boolean);
  const mentioned = [...extractSkills(fields.join('\n'))].sort();
  const draft = `Hi, I’m interested in the ${job.title} role at ${job.company_name}. ` +
    `Is the position still open, and which skills matter most to the team?\n\n` +
    `Would you be willing to share advice on applying or consider a referral?\n${job.url}`;
  openSheet('Prepare application', `${job.title} · ${job.company_name}`, `
    <div class="panel prep-panel">
      <div class="panel-title">Listing evidence</div>
      <p>${esc(displayLocation(job.location) || 'Location not listed')} · ${esc(sourceCheckExplanation(job))}</p>
      <p>Skill keywords mentioned (including known aliases): ${esc(mentioned.join(', ') || 'None recognized')}</p>
      <details><summary>Inspect available text</summary>
        <p>${esc(fields.join(' · '))}</p>
        ${job.description_snippet ? '' : '<p>No description snippet available.</p>'}
      </details>
      <p>Only the title, department and available snippet are checked. Mentions are not requirements or proof of qualifications.</p>
      <label for="prepSkills">Your skills (comma-separated)</label>
      <textarea id="prepSkills" class="notes-area" maxlength="400" rows="2" autocomplete="off" spellcheck="false" placeholder="Python, Go, Kubernetes"></textarea>
      <div id="skillEvidence" role="status"></div>
    </div>
    <div class="panel prep-panel">
      <label for="prepDraft">Referral draft · editable template</label>
      <p>Check the employer listing. Optionally add one specific, true example from your experience; don’t claim skills you can’t support. Review before copying. Nothing is sent. Closing clears the draft and skills.</p>
      <textarea id="prepDraft" class="notes-area" rows="9" autocomplete="off" spellcheck="false">${esc(draft)}</textarea>
      <button id="copyPrep" class="pill-btn">Copy draft</button>
    </div>`);
  const skills = document.getElementById('prepSkills');
  const evidence = document.getElementById('skillEvidence');
  skills.addEventListener('input', () => {
    const found = [], absent = [];
    for (const term of scoutTerms(skills.value)) {
      const literal = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const pattern = new RegExp(`(^|[^\\p{L}\\p{N}+#.])${literal}($|[^\\p{L}\\p{N}+#])`, 'iu');
      (fields.some(text => pattern.test(text)) ? found : absent).push(term);
    }
    evidence.innerHTML = found.length || absent.length
      ? `<p>Your skills mentioned literally: ${esc(found.join(', ') || 'None')}</p>
         <p>Not evidenced in available text: ${esc(absent.join(', ') || 'None')}</p>` : '';
  });
  document.getElementById('copyPrep').addEventListener('click', () =>
    copyText(document.getElementById('prepDraft').value, 'Draft copied'));
}

export function openJobDetail(jobHash, trigger, guestRow = null) {
  const j = S.loadedJobs.find(x => x.job_hash === jobHash) || (S.tracker[jobHash] && S.tracker[jobHash].job);
  if (!j) return;
  const match = S.resumeText ? computeMatchesForJobs([j]).get(j.job_hash) : null;
  const notes = getLocalNotes(j.job_hash);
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
  const seen = atsTime(j.last_seen_at);
  const observed = seen === null ? 'Unavailable' : new Date(seen).toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
  const original = review && href ? `<a class="pill-btn" href="${href}" target="_blank" rel="noopener noreferrer" data-event="apply">${label} ${ICON.ext}</a>` : '';
  const direct = !review && href ? `<a class="pill-btn primary" href="${href}" target="_blank" rel="noopener noreferrer" data-event="apply">Direct ATS Apply ${ICON.ext}</a>` : '';
  const dm = `Hi! I saw the ${j.title} opening at ${j.company_name}${j.location ? ` (${j.location})` : ''}. Would you be open to a referral? ${j.url}`;

  const html = `
    <div class="evidence-receipt">
    <div class="receipt-meta">
      ${freshnessBadge(j)}
      ${S.view !== 'tracker' && j.work_mode ? `<span class="tag t-neutral">${esc(j.work_mode)}</span>` : '<span class="tag t-neutral">Work mode unverified</span>'}
      <span class="tag t-neutral">${esc(j.ats_type || 'ats')}</span>
      ${j.department ? `<span class="tag t-neutral">${esc(j.department)}</span>` : ''}
      ${salaryLabel(j)}
    </div>
    <p class="receipt-status" data-tone="${tone}">
      <span class="receipt-kicker">Source status</span>
      <strong>${statusTitle}</strong>
      <span>${esc(statusDetail)}</span>
    </p>
    ${guestRow ? `<button type="button" class="pill-btn" id="sheetSave">${ICON.bookmark}<span></span></button>` : ''}

    <div class="panel receipt-route">
      <div class="panel-title">${review || caution ? 'Find this role' : 'Employer route'}</div>
      ${example ? '<p class="saved-search-note">Example only, not an available application.</p>' : `
      ${reference ? `<p class="listing-evidence">Posting reference: <strong>${esc(reference)}</strong></p>` : ''}
      ${review || caution ? `<p class="listing-evidence">${review ? esc(sourceCheckNote(j)) : ''} ${!href ? 'Job-specific link unavailable.' : ''}
        If the link fails or shows another job, search by title and location. Match the employer’s job ID before applying.</p>` : ''}
      <div class="card-actions">${direct}${fallback}${original}</div>`}
    </div>

    <div class="panel receipt-dates">
      <div class="panel-title">Listing date evidence</div>
      <p class="listing-evidence">${esc(freshnessExplanation(j))} ${esc(sourceCheckExplanation(j, !review && !note))}</p>
      ${example ? '' : `${listingTimeline(j.first_published_at, j.updated_at)}
      <dl class="receipt-observed"><div><dt>Last observed by Ghostless</dt><dd>${observed}</dd></div></dl>`}
      ${observationHistory(j)}
      <div class="xray-grid">
        <div class="xray-cell"><div class="k">${prior === 'unconfirmed' ? 'Last recorded age signal' : prior ? 'Earlier age signal' : 'ATS Age Signal'}</div><div class="v">${hasAtsDate(j) && listingAge(j) !== null ? listingAge(j) + (j.age_clamped ? '+ days' : ' days') : 'Unknown'}</div></div>
        <div class="xray-cell"><div class="k">Update Signals</div><div class="v">${j.repost_count || 0}x</div></div>
      </div>
      <p class="listing-evidence">ATS date signals, not proof of fake jobs. An update can provide an age signal when publication is unknown. Update signals can also be edits, not reposts.</p>
      ${href && j.ats_type !== 'workday' ? `<form class="check-form" method="post"><input type="hidden" name="url" value="${esc(j.url)}">
        <button class="pill-btn" type="submit">Receipt Card</button><span role="status"></span></form>` : ''}
    </div>

    ${match ? `
      <div class="panel">
        <div class="panel-title">Local Resume Keywords · ${match.score}%</div>
        <p class="listing-evidence">Text and skill similarity only, not a hiring probability or a personalized recommendation.</p>
        <div class="match-row" style="margin-top:0">
          ${match.matched.map(s => `<span class="tag t-skill-hit">✓ ${esc(s)}</span>`).join('')}
          ${match.missing.map(s => `<span class="tag t-skill-miss">+ ${esc(s)}</span>`).join('')}
        </div>
      </div>` : `
      <div class="panel" style="display:flex;align-items:center;justify-content:space-between;gap:10px">
        <div style="font-size:12.5px;color:var(--text-2)">No resume needed to apply. Optional: compare resume keywords privately on this browser.</div>
        <button class="pill-btn" data-command="resume">Match Resume</button>
      </div>`}

    ${j.description_snippet ? `
      <div class="panel">
        <div class="panel-title">Role Preview</div>
        <div style="font-size:12.5px;line-height:1.55;color:var(--text-2)">${esc(j.description_snippet)}</div>
      </div>` : ''}

    <div class="panel">
      <div class="panel-title">Warm Referral</div>
      <div class="card-actions">
        <a class="pill-btn" href="${esc(referrerUrl(j.company_name, j.location))}" target="_blank" rel="noopener noreferrer" data-event="referral_click">${ICON.users} Find Engineers ${ICON.ext}</a>
        <a class="pill-btn" href="${esc(recruiterUrl(j.company_name))}" target="_blank" rel="noopener noreferrer" data-event="referral_click">Recruiters &amp; EMs ${ICON.ext}</a>
        <button class="pill-btn" data-dm="${esc(dm)}">${ICON.copy} Copy DM</button>
      </div>
    </div>

    <div class="panel">
      <label class="panel-title" for="jobNotes">Private browser notes</label>
      <textarea id="jobNotes" class="notes-area" aria-describedby="jobNotesStatus" rows="3" placeholder="Referral contact, interview prep, compensation notes (saved only in your browser)…">${esc(notes)}</textarea>
      <p class="saved-search-note" id="jobNotesStatus" role="status"></p>
    </div>
    </div>
  `;
  openSheet(j.title, `${j.company_name} · ${displayLocation(j.location) || 'Global'}`, html, trigger);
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
    if (status !== 'NEW' && status !== 'SAVED') {
      if (document.activeElement === save) document.querySelector('#sheet [data-command=close]').focus();
      save.remove();
      return;
    }
    const saved = status === 'SAVED';
    expected = statusVersion(S.tracker[jobHash]);
    save.setAttribute('aria-pressed', String(saved));
    save.classList.toggle('matched', saved);
    save.title = saved ? 'Remove from Saved' : 'Save on this browser';
    save.querySelector('span').textContent = saved ? 'Saved locally' : 'Save to Tracker';
    // Keep the opener and draft mounted. Saving a guest role needs no new search.
    if (guestRow.dataset.trackerVersion !== expected) {
      guestRow.dataset.trackerVersion = expected;
      guestRow.querySelector('[data-action=save]').outerHTML = saveButton(status);
    }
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
      const saved = await updateLocalTracker(jobHash, entry => {
        if (noteVersion(entry) !== version) {
          conflict = true;
          return null;
        }
        return { status: 'SAVED', job: j, ...entry, notes: text, noteVersion: crypto.randomUUID(), updatedAt: Date.now() };
      });
      if (saved) {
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

export function openResumeDrawer(trigger) {
  const html = `
    <div class="privacy-banner">
      ${ICON.shield}
      <span>100% local in your browser — never uploaded to any server.</span>
    </div>

    <button class="dropzone" id="resumeDropzone" type="button" data-command="choose-file">
      <span class="dropzone-title">Drop your resume or browse files</span>
      <span class="dropzone-sub">PDF, TXT or Markdown · read on this browser only</span>
    </button>
      <input id="resumeFileInput" type="file" accept=".pdf,.txt,.md" style="display:none" />

    <div>
      <label class="panel-title" for="resumeTextarea">Or paste resume text</label>
      <textarea id="resumeTextarea" class="resume-area" rows="10" placeholder="Paste your resume summary, experience, and skills here (e.g. Python, Go, Distributed Systems, Kubernetes, PostgreSQL, LLM inference)…">${esc(S.resumeText)}</textarea>
    </div>

    <div class="card-actions" style="justify-content:space-between">
      <button class="pill-btn" data-command="clear-resume">Clear Resume</button>
      <button class="pill-btn primary" data-command="apply-resume">Score &amp; Rank Jobs Locally</button>
    </div>

    ${S.resumeSkills.size ? `
      <div class="panel">
        <div class="panel-title">Detected Skills (${S.resumeSkills.size})</div>
        <div class="match-row" style="margin-top:0">
          ${Array.from(S.resumeSkills).slice(0, 24).map(s => `<span class="tag t-skill-hit">${esc(s)}</span>`).join('')}
        </div>
      </div>` : ''}
  `;
  openSheet('Find your keyword matches', 'Optional resume matching · never uploaded or shared', html, trigger);

  const dz = document.getElementById('resumeDropzone');
  if (dz) {
    dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('drag'); });
    dz.addEventListener('dragleave', () => dz.classList.remove('drag'));
    dz.addEventListener('drop', e => {
      e.preventDefault();
      dz.classList.remove('drag');
      if (e.dataTransfer.files && e.dataTransfer.files[0]) handleResumeFile(e.dataTransfer.files[0]);
    });
  }
}

export async function handleResumeFile(file) {
  if (!file) return;
  try {
    toast(`Reading ${file.name} locally…`);
    const text = await parseResumeFileClientSide(file);
    const ta = document.getElementById('resumeTextarea');
    if (ta) ta.value = text;
    if (!setResumeText(text)) return;
    toast(`Matched ${S.resumeSkills.size} skills locally — zero server upload`);
    openResumeDrawer();
    if (S.view === 'jobs') { renderDock(); renderMain(); }
  } catch (err) {
    toast(err.message || 'Could not parse file — paste resume text below');
  }
}

export function applyResumeFromDrawer() {
  const ta = document.getElementById('resumeTextarea');
  const txt = ta ? ta.value.trim() : '';
  if (!txt) {
    toast('Paste resume text or drop a file first');
    return;
  }
  if (!setResumeText(txt)) return;
  closeSheet();
  toast(`Resume scored locally (${S.resumeSkills.size} skills detected) — sorted by Best Match`);
  if (S.view !== 'jobs') switchView('jobs');
  else { renderDock(); renderMain(); }
}

export function clearResume() {
  if (!setResumeText('')) return;
  const ta = document.getElementById('resumeTextarea');
  if (ta) ta.value = '';
  toast('Resume cleared from browser storage');
  closeSheet();
  renderDock();
  renderMain();
}
