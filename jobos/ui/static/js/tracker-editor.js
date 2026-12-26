import { ICON, S, esc, toast } from './core.js';
import { closeSheet, openSheet } from './drawers.js';
import {
  displayLocation, freshnessExplanation, isExampleJob, listingLinks, observationHistory, salaryLabel, sourceCheckExplanation
} from './feeds-metrics.js';
import { lockHelp, updateLocalTracker } from './storage.js';
import { listingTimeline } from './timeline.js';
import { STAGES, posting } from './tracker-data.js';

const PREP = ['Confirm the posting and requirements', 'Tailor my resume and examples', 'Review my answers'];
const CURRENCIES = ['AED', 'AUD', 'CAD', 'CHF', 'EUR', 'GBP', 'INR', 'NZD', 'SGD', 'USD'];
const AMOUNTS = {base: 'Annual base', bonus: 'Annual bonus', equity: 'Annualized equity', signing: 'One-time signing bonus'};
const amountPattern = /^\d{1,12}(?:\.\d{1,2})?$/;

function offerFields(offer) {
  return `<details><summary>Offer &amp; compensation</summary>
    <p>Enter annual amounts in one currency. Leave unknowns blank; enter 0 for none. Signing is separate.</p>
    <label>Offer currency<select data-currency>
      <option value="">Choose a currency</option>
      ${CURRENCIES.map(code => `<option ${offer?.currency === code ? 'selected' : ''}>${code}</option>`).join('')}
    </select></label>
    <div class="tracker-pair">
      ${Object.entries(AMOUNTS).map(([key, label]) => `<label>${label}
        <input data-amount="${key}" inputmode="decimal" autocomplete="off" value="${esc(offer?.[key])}">
      </label>`).join('')}
    </div>
  </details>`;
}

function minorUnits(value) {
  if (typeof value !== 'string' || !amountPattern.test(value)) return null;
  const [whole, fraction = ''] = value.split('.');
  return Number(whole) * 100 + Number(fraction.padEnd(2, '0'));
}

export function compareOffers(roles) {
  const groups = new Map();
  let count = 0;
  for (const [, {job, journey}] of roles) {
    const offer = journey?.offer;
    if (!offer || !CURRENCIES.includes(offer.currency)) continue;
    const {currency} = offer;
    if (!groups.has(currency)) groups.set(currency, []);
    const [base, bonus, equity, signing] = Object.keys(AMOUNTS).map(key => minorUnits(offer[key]));
    const total = [base, bonus, equity].includes(null) ? null : base + bonus + equity;
    const values = [base, bonus, equity, total, signing].map(value =>
      `<td>${value === null ? '—' : (value / 100).toLocaleString(undefined, {maximumFractionDigits: 2})}</td>`);
    groups.get(currency).push(`<tr><th scope="row">${esc(job?.company_name)} · ${esc(job?.title)}</th>${values.join('')}</tr>`);
    count++;
  }
  return `<details class="tracker-offers"><summary>Compare offers (${count})</summary>
    <p>${!count ? 'Open Notes &amp; details on a role to add an offer. ' : ''}No currency conversion.
      Annual totals require base, bonus and annualized equity. Signing is separate. A dash means unknown.</p>
    ${[...groups].map(([currency, rows]) => `<div class="tracker-table" tabindex="0" role="region" aria-label="${currency} offers">
      <table><caption>${currency}</caption>
        <thead><tr><th scope="col">Role</th><th scope="col">Base</th><th scope="col">Bonus</th>
          <th scope="col">Equity</th><th scope="col">Annual total</th><th scope="col">Signing</th></tr></thead>
        <tbody>${rows.join('')}</tbody>
      </table></div>`).join('')}
  </details>`;
}

function sourceDetails({job, chromeSave}, open) {
  if (!job) return '';
  const start = `<details ${open ? 'open' : ''}><summary>Listing &amp; date evidence</summary>`;
  if (chromeSave) {
    const link = posting(job.url, true);
    return `${start}<p>Chrome save, not verified by Ghostless. Check the employer and posting ID. No listing dates imported.</p>
      ${link ? `<p>${esc(link.url)}</p><a class="pill-btn" target="_blank" rel="noopener noreferrer nofollow"
        href="${esc(link.url)}">Try saved link ${ICON.ext}</a>` : 'Link unavailable'}</details>`;
  }
  if (isExampleJob(job)) return `${start}<p>Example only, not a confirmed opening.</p></details>`;
  const {href, reference, fallback} = listingLinks(job);
  return `${start}
    <p>Saved copy · Work mode unverified. Confirm availability and the employer’s job ID.</p>
    ${reference ? `<p>Posting reference: ${esc(reference)}</p>` : ''}
    <div class="card-actions">${href ? `<a class="pill-btn" href="${href}" target="_blank"
      rel="noopener noreferrer">Try saved link ${ICON.ext}</a>` : 'Job-specific link unavailable.'} ${fallback}</div>
    <p>${esc(sourceCheckExplanation(job))} ${esc(freshnessExplanation(job))}</p>
    ${listingTimeline(job, false)}
    ${observationHistory(job)}${salaryLabel(job)}
    ${job.description_snippet ? `<p>${esc(job.description_snippet)}</p>` : ''}
  </details>`;
}

function roundFields(round = {}) {
  return `<fieldset data-round>
    <legend>Interview round</legend>
    <div class="tracker-pair">
      <label>Round name<input data-name required maxlength="100" autocomplete="off" placeholder="Technical screen" value="${esc(round.name)}"></label>
      <label>Round date (optional)<input type="date" data-date value="${esc(round.date)}"></label>
    </div>
    <label>Round notes<textarea rows="2" data-notes autocomplete="off">
${esc(round.notes)}</textarea></label>
    <button class="text-action" type="button" data-drop-round>Remove round</button>
  </fieldset>`;
}

function privateEditor(entry, showSource) {
  const data = entry.journey || {};
  return `<div id="trackerEditor" class="tracker-private" spellcheck="false">
    <p><strong>${STAGES[entry.status] || 'Hidden'}</strong> · Browser only, not synced. Anyone using this browser profile can see these details.</p>
    ${sourceDetails(entry, showSource)}
    <label>Private browser notes<textarea id="jobNotes" class="notes-area" rows="3" autocomplete="off" aria-describedby="jobNotesStatus"></textarea></label>
    <label>Follow-up date (optional)<input type="date" data-follow-up value="${esc(data.followUp)}" aria-describedby="reminderHelp"></label>
    <p id="reminderHelp">Only shown here in Tracker. Clear the date to remove it. No email or push notifications.</p>
    <details><summary>Preparation checklist &amp; resume</summary>
      ${PREP.map((label, i) => `<label class="tracker-check"><input type="checkbox" data-prep ${data.prep?.[i] ? 'checked' : ''}>${label}</label>`).join('')}
      <div data-tracker-resume></div>
    </details>
    <details><summary>Interview rounds</summary>
      <div data-rounds>${(data.rounds || []).map(roundFields).join('')}</div>
      <button class="pill-btn" type="button" data-add-round>Add round</button>
    </details>
    <details><summary>Recruiter &amp; referral contacts</summary>
      <p>Names and contact details for your reference only. Nothing is sent.</p>
      <label>Recruiter contacts<textarea data-recruiter autocomplete="off" rows="2">
${esc(data.recruiter)}</textarea></label>
      <label>Referral contacts<textarea data-referral autocomplete="off" rows="2">
${esc(data.referral)}</textarea></label>
    </details>
    ${offerFields(data.offer)}
    <div class="tracker-actions">
      <p role="status" id="jobNotesStatus">Save changes before closing.</p>
      <button type="button" class="pill-btn primary" data-save-details>Save details</button>
    </div>
  </div>`;
}

function readDetails(root, message) {
  function invalid(field, text) {
    const section = field.closest('details');
    if (section) section.open = true;
    message.textContent = text;
    field.focus();
    return null;
  }
  const rounds = [];
  for (const round of root.querySelectorAll('[data-round]')) {
    const name = round.querySelector('[data-name]');
    if (!name.value.trim()) return invalid(name, 'Name the interview round or remove it.');
    rounds.push({name: name.value, date: round.querySelector('[data-date]').value, notes: round.querySelector('[data-notes]').value});
  }
  const badDate = root.querySelector('input[type=date]:invalid');
  if (badDate) return invalid(badDate, 'Enter a valid calendar date or clear it.');
  const currency = root.querySelector('[data-currency]');
  const amounts = {};
  for (const input of root.querySelectorAll('[data-amount]')) {
    const text = input.value.trim();
    if (text && !amountPattern.test(text)) return invalid(input, 'Use up to 12 digits and two decimals, without symbols or separators.');
    amounts[input.dataset.amount] = text;
  }
  const hasOffer = Object.values(amounts).some(Boolean);
  if (hasOffer && !CURRENCIES.includes(currency.value)) return invalid(currency, 'Choose a currency for these amounts.');
  return {
    rounds,
    prep: [...root.querySelectorAll('[data-prep]')].map(box => box.checked),
    followUp: root.querySelector('[data-follow-up]').value,
    recruiter: root.querySelector('[data-recruiter]').value,
    referral: root.querySelector('[data-referral]').value,
    offer: hasOffer ? {currency: currency.value, ...amounts} : null,
  };
}

async function mountResumePicker(root, job) {
  if (!job?.job_hash) return;
  const slot = root.querySelector('[data-tracker-resume]');
  let picker;
  try { picker = await import('./resume-versions.js'); }
  catch (error) {
    if (!(error instanceof TypeError)) throw error;
    slot.textContent = 'Local resume versions are unavailable. Your other details can still be saved.';
    return;
  }
  if (!root.isConnected) return;
  slot.innerHTML = picker.renderResumeVersionPicker(job.job_hash, isExampleJob(job) ? null : job.url);
  picker.initResumeVersionPicker(root);
}

export function openTrackerEditor(jobHash, trigger, refresh) {
  const entry = S.tracker[jobHash];
  if (!entry || entry.status === 'NEW') {
    refresh();
    toast('This role is no longer in Tracker.');
    return;
  }
  if (entry.journey !== undefined && (!Array.isArray(entry.journey?.rounds) ||
      !entry.journey.rounds.every(round => round && typeof round.name === 'string'))) {
    toast('These application details could not be read. Nothing was changed.');
    return;
  }
  const {job} = entry;
  openSheet(job?.title || 'Listing details unavailable', [job?.company_name, displayLocation(job?.location)].filter(Boolean).join(' · '),
    privateEditor(entry, trigger.dataset.openRole === 'source'), trigger);
  const root = document.getElementById('trackerEditor');
  const notes = root.querySelector('#jobNotes');
  notes.value = entry.notes ?? '';
  const originalNote = notes.value;
  const message = root.querySelector('#jobNotesStatus');
  const rounds = root.querySelector('[data-rounds]');
  const add = root.querySelector('[data-add-round]');
  let detailsChanged = false;
  function changed(event) {
    if (event?.target.closest('[data-tracker-resume]')) return;
    if (event?.target !== notes) detailsChanged = true;
    message.textContent = 'Unsaved changes. Save before closing.';
  }
  root.addEventListener('input', changed);
  root.addEventListener('change', changed);
  mountResumePicker(root, job);
  add.addEventListener('click', () => {
    rounds.insertAdjacentHTML('beforeend', roundFields());
    rounds.lastElementChild.querySelector('[data-name]').focus();
    changed();
  });
  rounds.addEventListener('click', event => {
    if (!event.target.matches('[data-drop-round]')) return;
    event.target.closest('[data-round]').remove();
    add.focus();
    changed();
  });
  root.querySelector('[data-save-details]').addEventListener('click', async () => {
    const editNote = notes.value !== originalNote;
    if (!editNote && !detailsChanged) return closeSheet();
    const journey = detailsChanged && readDetails(root, message);
    if (detailsChanged && !journey) return;
    let conflict = false;
    root.inert = true;
    const saved = await updateLocalTracker(jobHash, current => {
      if (!current || current.status === 'NEW' || (detailsChanged && current.journey?.version !== entry.journey?.version) ||
          (editNote && (current.noteVersion !== entry.noteVersion || current.notes !== entry.notes))) {
        conflict = true;
        return null;
      }
      return {
        ...current, updatedAt: Date.now(),
        ...(detailsChanged ? {journey: {...current.journey, ...journey, version: crypto.randomUUID()}} : {}),
        ...(editNote ? {notes: notes.value, noteVersion: crypto.randomUUID()} : {}),
      };
    });
    root.inert = false;
    if (!saved) {
      if (conflict) refresh();
      message.textContent = conflict
        ? 'Changed in another tab. This draft was not saved. Copy your edits before closing and reopening.'
        : navigator.locks ? 'Details not saved. Check browser storage and retry.' : lockHelp;
      root.querySelector('[data-save-details]').focus();
      return;
    }
    refresh();
    if (root.closest('#sheet.open')) closeSheet();
    toast('Application details saved on this browser.');
  });
}
