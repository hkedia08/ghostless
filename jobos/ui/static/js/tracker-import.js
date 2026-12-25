import { S, esc, toast } from './core.js';
import { closeSheet, openSheet } from './drawers.js';
import { statusVersion } from './job-actions.js';
import { lockHelp, writeTracker } from './storage.js';
import { posting, postingIndex } from './tracker-data.js';

function field(value, max) {
  return typeof value === 'string' && value.length <= max && !/[\x00-\x1f\x7f]/.test(value);
}

function reviewFile(data) {
  if (data?.format !== 'ghostless-saved-jobs' || data.version !== 1 ||
      !Array.isArray(data.jobs) || !data.jobs.length || data.jobs.length > 100 ||
      Object.keys(data).some(key => !['format', 'version', 'jobs'].includes(key))) return null;
  const stored = postingIndex(S.tracker), seen = new Set();
  return data.jobs.map(row => {
    const link = posting(row?.url, true);
    if (!link || !field(row.title, 200) || !row.title.trim() || !field(row.company, 120) ||
        !row.company.trim() || (row.location !== undefined && !field(row.location, 120)) ||
        Object.keys(row).some(key => !['title', 'company', 'url', 'location'].includes(key))) {
      return {skip: 'Invalid job or unsupported listing URL'};
    }
    const current = stored.get(link.key);
    if (seen.has(link.key) || (current && current.entry.status !== 'NEW')) {
      return {skip: 'Duplicate posting', url: link.url};
    }
    seen.add(link.key);
    return {
      key: link.key, restore: current?.hash, version: statusVersion(current?.entry),
      job: {title: row.title.trim(), company_name: row.company.trim(), location: row.location?.trim() || '',
        url: link.url, ats_type: link.ats},
    };
  });
}

function reviewRow({job, skip, url, restore}, index) {
  if (skip) return `<li class="saved-search-note">Row ${index + 1} skipped: ${skip}${url ? ` · ${esc(url)}` : ''}</li>`;
  return `<li><label><input type="checkbox" value="${index}" ${restore ? '' : 'checked'}>
    <span><strong>${esc(job.title)}</strong> · ${esc(job.company_name)} ${esc(job.location)}
      <small>${esc(job.url)}</small>
      ${restore ? '<small>Restore previously removed role with existing details</small>' : ''}</span>
    </label></li>`;
}

// Check the entire selection again under the same lock as Save. Never replace an existing application.
function importRows(tracker, rows) {
  const stored = postingIndex(tracker);
  const additions = [];
  for (const row of rows) {
    const current = stored.get(row.key);
    if (current?.hash !== row.restore || statusVersion(current?.entry) !== row.version ||
        (current && current.entry.status !== 'NEW')) return false;
    const hash = current?.hash ?? `chrome-${crypto.randomUUID()}`;
    const entry = current?.entry ?? {chromeSave: true, job: {...row.job, job_hash: hash}};
    additions.push([hash, {...entry, status: 'SAVED', statusVersion: crypto.randomUUID(), updatedAt: Date.now()}]);
  }
  for (const [hash, entry] of additions) tracker[hash] = entry;
  return true;
}

export function reviewChromeSaves(trigger, refresh) {
  openSheet('Import Chrome saves', 'Review before saving. This file stays in your browser.', `
    <div id="trackerImport" class="tracker-private">
      <label>Ghostless saved jobs JSON
        <input type="file" accept=".json,application/json">
      </label>
      <p>Choose a UTF-8 export with 1–100 jobs (up to 512 KB). Only direct Greenhouse, Lever, Ashby and
        SmartRecruiters listings are supported. Nothing is fetched or verified.</p>
      <p role="status"></p>
      <ul class="tracker-review"></ul>
      <div class="tracker-actions">
        <button class="pill-btn primary" type="button" disabled>Import selected</button>
        <button class="pill-btn" type="button" data-command="close">Cancel</button>
      </div>
    </div>`, trigger);
  const root = document.getElementById('trackerImport');
  const chooser = root.querySelector('input[type=file]');
  const review = root.querySelector('ul');
  const message = root.querySelector('[role=status]');
  const confirm = root.querySelector('.primary');
  let rows = [];
  const selection = () => [...review.querySelectorAll('input:checked')].map(input => rows[Number(input.value)]);
  function update() {
    const count = selection().length;
    confirm.disabled = count === 0;
    message.textContent = `${count} selected · ${rows.filter(row => row.skip).length} skipped. Review the links before importing.`;
  }
  review.addEventListener('change', update);
  chooser.addEventListener('change', async () => {
    const file = chooser.files[0];
    confirm.disabled = true;
    review.replaceChildren();
    rows = [];
    if (!file || file.size > 512 * 1024) {
      message.textContent = 'Choose a JSON file up to 512 KB.';
      return;
    }
    message.textContent = 'Reading locally…';
    let data;
    try {
      const text = new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer());
      data = JSON.parse(text);
    } catch (error) {
      if (!(error instanceof SyntaxError || error instanceof TypeError || error instanceof DOMException)) throw error;
      if (file === chooser.files[0]) message.textContent = 'Cannot read this file as UTF-8 JSON. Nothing imported.';
      return;
    }
    if (file !== chooser.files[0] || !root.closest('#sheet.open')) return;
    const reviewed = reviewFile(data);
    if (!reviewed) {
      message.textContent = 'Expected a Ghostless saved jobs v1 export with 1–100 jobs. Nothing imported.';
      return;
    }
    rows = reviewed;
    review.innerHTML = rows.map(reviewRow).join('');
    update();
  });
  confirm.addEventListener('click', async () => {
    const chosen = selection();
    if (!chosen.length || confirm.disabled) return;
    review.inert = chooser.disabled = confirm.disabled = true;
    let changed = false;
    const saved = await writeTracker(tracker => {
      if (!root.closest('#sheet.open')) return false;
      changed = !importRows(tracker, chosen);
      return !changed;
    });
    if (!saved) {
      review.inert = chooser.disabled = false;
      if (changed) {
        refresh();
        review.replaceChildren();
        message.textContent = 'Tracker changed in another tab. Nothing imported. Choose the file again to review.';
        chooser.value = '';
      } else {
        confirm.disabled = false;
        message.textContent = navigator.locks ? 'Import not saved. Check browser storage and retry.' : lockHelp;
      }
      return;
    }
    refresh();
    if (root.closest('#sheet.open')) closeSheet();
    toast(`${chosen.length} Chrome save(s) added to this browser.`);
  });
}
