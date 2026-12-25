import { esc } from './core.js';

const path = '/api/me/outcome-insights';
const notice = 'first-interview-invitation-v1';
const options = choices => Object.entries(choices).map(([key, label]) =>
  `<option value="${esc(key)}">${esc(label)}</option>`).join('');

function summary(data) {
  if (!data.collecting) return '<p>Sharing is off. You can still withdraw your reports.</p>';
  const rows = data.items.map(item => `<li><strong>${esc(item.company)}</strong>:
    ${esc(item.accounts)} accounts reported waiting ${esc(item.wait)} from application to reply.</li>`).join('');
  return `<p><strong>${esc(data.signal)}</strong><br>Replies received in ${esc(data.window_utc)} (UTC)</p>
    ${rows ? `<ul class="ws-matches">${rows}</ul>` : '<p>No groups to show for this window.</p>'}
    <p class="saved-search-note">${esc(data.limitations)}</p>`;
}

function shareForm(form) {
  if (form.notice !== notice) return '<p role="alert">Sharing terms changed. Reload before sharing.</p>';
  return `<details class="panel">
    <summary class="ws-section-title" style="cursor:pointer;min-height:44px">Share an invitation (optional)</summary>
    <form class="ws-form" method="post" autocomplete="off" aria-label="Share an interview invitation">
      <p class="ws-meta">Only report your own application if the first substantive reply was an invitation to interview
        in ${esc(form.month)} (UTC). Ignore automatic receipts. Skip this if unsure.</p>
      <div class="ws-row">
        <label class="ws-field">Employer<select name="company" required>
          <option value="">Choose employer</option>${options(form.companies)}</select></label>
        <label class="ws-field">Time from application to invitation<select name="wait" required>
          <option value="">Choose wait</option>${options(form.waits)}</select></label>
      </div>
      <p class="saved-search-note">Ghostless links the employer, wait range, reply month and consent to your account
        for next month's group results, visible only to signed-in users. No tracker data is used.
        Withdraw here anytime to delete your report. Earlier views cannot be recalled. The one-report monthly limit
        still applies. Cleanup runs on the next pilot startup or new report after the following month.</p>
      <label class="ws-check"><input type="checkbox" name="consent" required>
        I confirm this happened to me and consent to including this one report in group results.</label>
      <button type="submit" class="pill-btn primary">Share this report</button>
    </form>
  </details>`;
}

async function load(root, api, message = '') {
  root.innerHTML = '<p class="ws-meta" role="status" tabindex="-1">Loading employer insights...</p>';
  const status = root.firstElementChild;
  let data;
  try {
    data = await api(path);
    if (!root.isConnected) return;
    root.insertAdjacentHTML('beforeend', `${summary(data)}
      <div class="card-actions">${data.shared_months.map(month =>
        `<button type="button" class="pill-btn" data-withdraw="${esc(month)}">Withdraw ${esc(month)} report</button>`
      ).join('')}</div>
      ${data.form ? shareForm(data.form) : `<p class="saved-search-note">${esc(data.unavailable)}</p>`}`);
  } catch (error) {
    status.textContent = `${message} Could not load results. ${error.message} Close and reopen to refresh.`;
    return;
  }
  status.textContent = message;
  if (message) status.focus();

  async function save(body) {
    if (!root.isConnected || root.ariaBusy === 'true') return;
    root.ariaBusy = 'true';
    const buttons = root.querySelectorAll('button');
    buttons.forEach(button => { button.disabled = true; });
    status.textContent = 'Saving...';
    try {
      const result = await api(path, {method: 'POST', body});
      if (!result?.ok) throw new Error('Could not confirm the change.');
    } catch (error) {
      const consent = root.querySelector('[name=consent]');
      if (consent) consent.checked = false;
      buttons.forEach(button => { button.disabled = false; });
      status.textContent = error.status ? error.message : 'Change not confirmed. Close and reopen before trying again.';
      status.focus();
      return;
    } finally {
      root.ariaBusy = 'false';
    }
    if (!root.isConnected) return;
    if (!data.collecting && data.shared_months.length === 1) {
      status.textContent = 'Report withdrawn. Sharing is off.';
      root.replaceChildren(status);
      status.focus();
      return;
    }
    await load(root, api, body.action === 'withdraw' ? 'Report withdrawn.' : 'Report shared. Withdraw it here anytime.');
  }

  root.querySelectorAll('[data-withdraw]').forEach(button => button.addEventListener('click', () =>
    save({action: 'withdraw', month: button.dataset.withdraw})));
  root.querySelector('form')?.addEventListener('submit', event => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    save({action: 'share', month: data.form.month, company: values.get('company'), wait: values.get('wait'),
      notice, consent: values.has('consent')});
  });
}

export function mountOutcomeInsights(panel, api) {
  function toggle() {
    panel.querySelector('div')?.remove();
    if (panel.open) load(panel.appendChild(document.createElement('div')), api);
  }
  panel.addEventListener('toggle', toggle);
  if (panel.open) toggle();
}
