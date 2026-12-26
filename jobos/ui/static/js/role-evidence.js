import { S, SKILL_ALIASES, SKILL_LEXICON, esc } from './core.js';
import { extractSkills, resumeMention, roleFields, roleScope, tokenize } from './resume-matcher.js';

const negated = /\b(?:not|no|without|never|except|unless)\b|n['’]t\b/i;

export function roleTerms(job) {
  const parts = roleFields(job).flatMap(field => field.split(/(?<=[.!?])\s+|[;|\n]/));
  const terms = extractSkills(parts.filter(part => !negated.test(part)).join('\n'));
  const context = tokenize(`${job.company_name || ''} ${job.location || ''}`);
  if (!negated.test(job.title)) {
    for (const term of tokenize(job.title).keys()) {
      if (term.length >= 3 && term.length <= 36 && !context.has(term) && !Object.hasOwn(SKILL_ALIASES, term)) terms.add(term);
    }
  }
  return terms;
}

function heading(text) {
  if (/^(?:requirements?|required|mandatory|must[- ]haves?|(?:required|minimum) (?:skills|qualifications|requirements|experience))$/i.test(text)) return 'required';
  if (/^(?:preferred|optional|(?:nice|good)[- ]to[- ]haves?|bonus(?: points)?|preferred (?:skills|qualifications|experience))$/i.test(text)) return 'preferred';
  if (/^experience$/i.test(text)) return 'experience';
  return '';
}

function priority(text, section) {
  // Do not turn alternatives, negations or mixed clauses into individual requirements.
  if (negated.test(text) || /\b(?:or|either|one of|instead|but|such as|for example)\b/i.test(text) ||
      text.replace(/\b(?:ci\/cd|tcp\/ip|a\/b testing)\b/gi, '').includes('/')) return 'other';
  if (section === 'experience') return '';
  const must = section === 'required' || /^(?:you must|must[- ]have|we require|requirements include|minimum of \d+)\b|\b(?:required|mandatory|a must(?:[- ]have)?)\)?[.!]?$/i.test(text);
  const want = section === 'preferred' || /^(?:we prefer|bonus points for|preferred skills include)\b|\b(?:preferred|optional|a plus|a bonus|nice[- ]to[- ]have)\)?[.!]?$/i.test(text);
  if ((must && want) || (must && /\b(?:preferred|optional|bonus|a plus|nice[- ]to[- ]have)\b/i.test(text)) ||
      (want && /\b(?:required|mandatory|must)\b/i.test(text))) return 'other';
  return must ? 'required' : want ? 'preferred' : '';
}

function experienceTarget(part, kind) {
  const years = part.match(/\b(\d{1,2})\s*\+?\s*(?:years?|yrs?|yoe)\b/i);
  if (!years || !/\b(?:experience|working|yoe|(?:years?|yrs?) (?:of|with|in))\b/i.test(part)) return null;
  // Only compare a single, explicitly required duration. Quote ranges and alternatives as-is.
  const before = part.slice(0, years.index).replace(/^[^:]*:\s*/, '').replace(/^experience\s*:/i, '').trim();
  const after = part.slice(years.index + years[0].length);
  const simple = /^(?:(?:you )?must have|we require)?\s*(?:at least|minimum of)?$/i.test(before)
    && !/\b(?:to|and)\s+\d|\b(?:years?|yrs?|yoe)\b/i.test(after);
  return {part, minimum: kind === 'required' && simple ? Number(years[1]) : null};
}

function excerpt(text) {
  return text.length > 180 ? text.slice(0, 180).trimEnd() + '…' : text;
}

function descriptionEvidence(description) {
  const priorities = new Map(), experience = [], sentences = [];
  const bullet = /^\s*(?:[-*•]|\d+[.)])\s+/;
  let section = '', first = false;
  for (const line of description.split(/\r\n?|\n/)) {
    const text = line.replace(bullet, '').trim();
    const label = heading(text.replace(/:$/, '').trim());
    if (!text || label || text.endsWith(':')) {
      section = label;
      first = true;
      continue;
    }
    // A heading covers the following item and contiguous lists, not later prose.
    const listItem = bullet.test(line) || (section && text.toLowerCase().split(/,|\band\b/).every(term => SKILL_LEXICON.includes(term.trim())));
    if (!first && !listItem) section = '';
    first = false;
    let inherited = section;
    // Scanner format: intro | Required: item; item. Preferred: item; item. Experience: item.
    for (const sentence of text.split(/(?<=[.!?])\s+|•|\|(?=\s*(?:required|preferred|experience)\s*:)/i)) {
      if (!sentence.trim()) continue;
      sentences.push(sentence.trim());
      let group = inherited;
      inherited = '';
      for (const clause of sentence.split(/;|,\s*(?=(?:required|preferred|optional|experience)\s*:)/i)) {
        const part = clause.trim();
        if (part.includes(':')) group = heading(part.split(':', 1)[0].trim()) || group;
        const kind = priority(part, group);
        if (kind) {
          for (const skill of extractSkills(part)) {
            const previous = priorities.get(skill);
            priorities.set(skill, {kind: previous && previous.kind !== kind ? 'other' : kind, part});
          }
        }
        const target = experienceTarget(part, kind);
        if (target) experience.push(target);
      }
    }
    if (!listItem) section = '';
  }
  const actions = sentences.filter(text => /\b(?:you will|you['’]ll|build|design|deliver|develop|lead|maintain|manage|own|support|test)\b/i.test(text));
  const summary = (actions.length ? actions : sentences).slice(0, 2).map(excerpt);
  return {priorities, summary, experience};
}

function skillGroup(label, skills, compare, priorities) {
  if (!skills.length) return '';
  const seen = skills.filter(skill => S.resumeSkills.has(skill));
  const absent = skills.filter(skill => !S.resumeSkills.has(skill));
  const sources = priorities ? [...new Set(skills.map(skill => priorities.get(skill).part))] : [];
  return `<div><dt>${label}</dt>${compare ? `
    ${seen.length ? `<dd>In resume text: ${esc(seen.join(', '))}</dd>` : ''}
    ${absent.length ? `<dd>Not found in resume text: ${esc(absent.join(', '))}</dd>` : ''}`
    : `<dd>${esc(skills.join(', '))}</dd>`}
    ${sources.slice(0, 2).map(text => `<dd><q>${esc(excerpt(text))}</q></dd>`).join('')}</div>`;
}

function resumeSuggestion(skills) {
  const skill = skills.find(term => S.resumeSkills.has(term));
  if (!skill) return '';
  const mention = resumeMention(skill);
  if (!mention) return '';
  return `<p class="resume-suggestion"><strong>Resume suggestion</strong> · Line ${mention.line} of your extracted text mentions
    <strong>${esc(mention.term)}</strong>. ${mention.term !== skill ? `If accurate, include the equivalent term ${esc(skill)} once.` : ''}
    If you used it, describe your own contribution, what changed and a result you can verify.
    Only include numbers you can support.</p>`;
}

function experienceChecks(experience, prepare) {
  if (!experience.length) return '<p>No numeric experience target recognized. Check the full listing.</p>';
  return `<h3>Experience to check</h3>
    <p>Up to three excerpts. We don’t infer tenure from dates, titles or skill mentions.</p>
    ${experience.slice(0, 3).map(({part, minimum}, index) => `<div class="experience-check">
      <q id="experienceScope${index}">${esc(part)}</q>
      ${prepare && minimum ? `<label>Your years for this requirement (optional)
        <input type="number" min="0" max="100" step="any" inputmode="decimal" autocomplete="off"
          aria-describedby="experienceScope${index}" data-min-years="${minimum}">
      </label><p role="status">Your experience is unknown until you enter it.</p>` : ''}
    </div>`).join('')}`;
}

export function renderRoleEvidence(job, {pasted = '', prepare = false, comparisonOnly = false} = {}) {
  const description = pasted.trim() || (typeof job.description_snippet === 'string' ? job.description_snippet.trim() : '');
  const fields = roleFields(job, description);
  const {priorities, summary, experience} = descriptionEvidence(description);
  const groups = {required: [], preferred: [], other: []};
  for (const skill of [...extractSkills(fields.join('\n'))].sort()) {
    groups[priorities.get(skill)?.kind || 'other'].push(skill);
  }
  const explicit = [...groups.required, ...groups.preferred];
  const skills = [...explicit, ...groups.other];
  const compare = S.resumeTokens?.size || S.resumeSkills.size;
  const comparison = `<h3>Skill keywords mentioned</h3>
    ${skills.length ? `<dl>
      ${skillGroup('Required', groups.required, compare, priorities)}
      ${skillGroup('Preferred', groups.preferred, compare, priorities)}
      ${skillGroup('Other mentions', groups.other, compare)}</dl>
      <p>Known aliases count. Only explicit description wording sets priority. Other mentions can include alternatives or negations.
        ${compare ? 'A mention does not prove proficiency and an absent keyword does not prove a gap.' : ''}</p>`
      : '<p>No recognized skill keywords in the available text.</p>'}
    ${S.resumeText && !compare ? '<p>No comparable resume terms. Check the extracted text.</p>' : ''}
    ${compare ? resumeSuggestion(skills.filter(skill => priorities.get(skill)?.kind !== 'other')) : ''}`;
  if (comparisonOnly) return comparison;
  return `<div class="match-evidence">
    ${description ? `<h3>Job summary · ${pasted.trim() ? 'your pasted text' : 'listing snippet'}</h3>
      ${summary.map(text => `<p class="role-excerpt"><q>${esc(text)}</q></p>`).join('')}
      <p>Excerpts only. The text may be incomplete.</p>`
    : `<p><strong>Limited evidence · ${esc(roleScope(job))}.</strong> No description snippet available.
        Responsibilities, requirements and experience expectations are unknown.</p>`}
    <details><summary>Inspect available text</summary><p class="role-source">${esc(fields.join('\n'))}</p></details>
    <div data-resume-comparison>${comparison}</div>
    ${prepare && explicit.length ? `<label>Skill I still need to learn (optional)
      <select id="prepGap" autocomplete="off"><option value="">No gap confirmed</option>
        ${explicit.map(term => `<option>${esc(term)}</option>`).join('')}</select></label>
      <p id="prepGapAdvice" role="status"></p>` : ''}
    ${description ? experienceChecks(experience, prepare) : ''}
  </div>`;
}

export function updateGapCheck(event) {
  const input = event.target;
  if (input.id === 'prepGap') {
    document.getElementById('prepGapAdvice').textContent = input.value
      ? `You marked ${input.value} as a gap. Leave it off your skills list and check whether related experience counts.` : '';
  }
  if (!input.hasAttribute('data-min-years')) return;
  const status = input.closest('.experience-check').querySelector('[role=status]');
  const years = input.valueAsNumber;
  const minimum = Number(input.dataset.minYears);
  if (!input.validity.valid) status.textContent = 'Enter a number of years between 0 and 100.';
  else if (!Number.isFinite(years)) status.textContent = 'Your experience is unknown until you enter it.';
  else if (years < minimum) status.textContent = `Self-reported gap: ${years} versus ${minimum} years. Check whether equivalent experience counts; keep your dates accurate.`;
  else status.textContent = 'Your entry meets this time threshold only. Show the relevant work and dates if accurate.';
}
