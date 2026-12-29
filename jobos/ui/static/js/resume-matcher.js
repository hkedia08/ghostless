import { LS_KEYS, S, SKILL_ALIASES, SKILL_LEXICON, STOPWORDS, esc, pingEvent, toast } from './core.js';
import { alertLimit, searchAlertForm, searchAlertSupported } from './discovery.js';
import { hasAtsDate, isExampleJob, listingAge } from './feeds-metrics.js';
import { readResumePdf } from './resume-pdf.js';

/* ---- 100% Client-Side Resume Matcher (TF-IDF + Curated Skill Overlap) ---- */
export function tokenize(text) {
  const words = String(text || '').toLowerCase().match(/[a-z][a-z0-9+#.-]{1,}/g) || [];
  const freq = new Map();
  for (const w of words) {
    const clean = w.replace(/^[.-]+|[.-]+$/g, '');
    if (clean.length < 2 || STOPWORDS.has(clean)) continue;
    freq.set(clean, (freq.get(clean) || 0) + 1);
  }
  return freq;
}

const skillRules = SKILL_LEXICON.map(term => {
  const literal = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return {term, skill: SKILL_ALIASES[term] || term, pattern: new RegExp(`(^|[^a-z0-9+#.])${literal}($|[^a-z0-9+#])`, 'i')};
});

export function extractSkills(text) {
  const low = String(text || '').toLowerCase();
  const found = new Set();
  for (const {skill, pattern} of skillRules) {
    if (pattern.test(low)) found.add(skill);
  }
  return found;
}

export function resumeMention(skill) {
  let first = Infinity, term;
  for (const rule of skillRules) {
    if (rule.skill !== skill) continue;
    const hit = rule.pattern.exec(S.resumeText);
    if (hit && hit.index + hit[1].length < first) {
      first = hit.index + hit[1].length;
      term = rule.term;
    }
  }
  return term ? {term, line: S.resumeText.slice(0, first).split(/\r\n?|\n/).length} : null;
}

export function roleFields(job, description = job.description_snippet) {
  return [job.title, job.department, description].filter(value => typeof value === 'string' && value.trim());
}

export const NEGATED = /\b(?:not|no|without|never|except|unless)\b|n['’]t\b/i;
const LEADING_NEGATION = /^(?:not|no|without|never|except|unless)\b/i;
const BARE_NEGATION = /^(?:(?:is|are)\s+)?(?:not|never)\s+(?:required|needed|necessary|mandatory|expected)\W*$/i;
const PREDICATE = /\b(?:is|are|be|required|needed|necessary|expected|mandatory|optional|preferred|must|should|will|needs?|uses?)\b|n['’]t\b/i;

// Comma and parenthesis segments without a predicate are list items: they join the following clause
// ("Python, Kubernetes are not required") or the phrase they follow. A segment that opens with a
// negation ("not Kubernetes", "no relocation") starts its own clause.
export function roleClauses(text) {
  const clauses = [];
  for (const part of String(text).split(/(?<=[.!?])\s+|[;|\n]|\s+(?=\b(?:but|whereas|although|though|however|while)\b)/i)) {
    let pending = '', emitted = false;
    for (const raw of part.split(/[,()]/)) {
      const segment = raw.trim();
      if (!segment) continue;
      if (BARE_NEGATION.test(segment)) {
        if (pending) clauses.push(`${pending}, ${segment}`);
        else if (clauses.length) clauses[clauses.length - 1] += `, ${segment}`;
        else clauses.push(segment);
        pending = '';
        emitted = true;
        continue;
      }
      if (LEADING_NEGATION.test(segment) && pending) {
        clauses.push(pending);
        pending = '';
      }
      // List items after a complete phrase ("You do not need Kubernetes, Docker or Python") continue it.
      if (!pending && emitted && !LEADING_NEGATION.test(segment) && !PREDICATE.test(segment)) {
        clauses[clauses.length - 1] += `, ${segment}`;
        continue;
      }
      pending = pending ? `${pending}, ${segment}` : segment;
      if (PREDICATE.test(segment)) {
        clauses.push(pending);
        pending = '';
        emitted = true;
      }
    }
    if (pending) clauses.push(pending);
  }
  return clauses;
}

export function affirmedText(fields) {
  return fields.flatMap(roleClauses).filter(part => !NEGATED.test(part)).join('\n');
}

// Negated clauses such as "Kubernetes is not required" are not shared evidence.
export function affirmedRoleText(job) {
  return affirmedText(roleFields(job));
}

export function roleScope(job) {
  if (typeof job.description_snippet === 'string' && job.description_snippet.trim()) return 'Includes a snippet';
  const fields = roleFields(job);
  if (!fields.length) return 'No role text';
  if (fields.length > 1) return 'Title and department only';
  return fields[0] === job.title ? 'Title only' : 'Department only';
}

// Keep the actual page calculation with its listing, not in the job saved to Tracker.
// Re-scoring one listing in a drawer would change the IDF weights.
let pageRanks = new WeakMap();

export function setResumeText(text, { persist = true, silent = false } = {}) {
  const resumeText = String(text || '').trim();
  if (persist) {
    try {
      if (resumeText) localStorage.setItem(LS_KEYS.resume, resumeText);
      else localStorage.removeItem(LS_KEYS.resume);
    } catch {
      toast('Resume storage could not be changed. Previous browser data was kept.');
      return false;
    }
  }
  S.page = 1;
  pageRanks = new WeakMap();
  S.resumeText = resumeText;
  if (S.resumeText) {
    S.resumeTokens = tokenize(S.resumeText);
    S.resumeSkills = extractSkills(S.resumeText);
    if (!silent) {
      pingEvent('resume_match');
      if (S.sort !== 'match') S.sort = 'match';
    }
  } else {
    S.resumeTokens = null;
    S.resumeSkills = new Set();
    if (S.sort === 'match') S.sort = 'freshest';
  }
  updateResumeButton();
  return true;
}

export function updateResumeButton() {
  const btn = document.getElementById('resumeBtn');
  const txt = document.getElementById('resumeBtnTxt');
  if (!btn || !txt) return;
  if (S.resumeText) {
    btn.classList.remove('primary');
    btn.classList.add('matched');
    txt.textContent = `Resume · ${S.resumeSkills.size} skills`;
  } else {
    btn.classList.remove('matched');
    btn.classList.remove('primary');
    txt.textContent = 'Match Resume (100% Local PDF)';
  }
}

export function computeMatchesForJobs(jobs) {
  if (!S.resumeText || !S.resumeTokens || !jobs.length) {
    return new Map();
  }
  // Build document frequency across loaded jobs for IDF weighting
  const docCount = jobs.length;
  const df = new Map();
  const jobDocs = jobs.map(j => {
    const role = affirmedRoleText(j);
    const blob = `${role} ${j.domain || ''} ${j.company_name || ''} ${j.location || ''} ${j.work_mode || ''}`;
    const tf = tokenize(blob);
    const skills = extractSkills(blob);
    for (const term of tf.keys()) df.set(term, (df.get(term) || 0) + 1);
    return { job: j, tf, skills };
  });

  const results = new Map();
  for (const doc of jobDocs) {
    // Cosine TF-IDF similarity
    let dot = 0, normA = 0, normB = 0;
    const shared = [];
    for (const [term, count] of S.resumeTokens.entries()) {
      const idf = Math.log((docCount + 2) / ((df.get(term) || 0) + 1)) + 1;
      const wa = (1 + Math.log(count)) * idf;
      normA += wa * wa;
      const jb = doc.tf.get(term);
      if (jb) {
        const wb = (1 + Math.log(jb)) * idf;
        dot += wa * wb;
        shared.push({term, weight: wa * wb});
      }
    }
    for (const [term, count] of doc.tf.entries()) {
      const idf = Math.log((docCount + 2) / ((df.get(term) || 0) + 1)) + 1;
      const wb = (1 + Math.log(count)) * idf;
      normB += wb * wb;
    }
    const cosine = (normA > 0 && normB > 0) ? (dot / (Math.sqrt(normA) * Math.sqrt(normB))) : 0;

    // Strict skill overlap from curated engineering/tech skill lexicon only (never raw title fluff)
    const matched = [];
    const missing = [];
    for (const sk of doc.skills) {
      if (S.resumeSkills.has(sk)) matched.push(sk);
      else missing.push(sk);
    }
    const skillRatio = (matched.length + missing.length) > 0
      ? (matched.length / (matched.length + missing.length))
      : 0;

    const textPoints = cosine * 68;
    const skillPoints = skillRatio * 48;
    const bonus = Math.min(12, matched.length * 3);
    const score = Math.max(5, Math.min(99, Math.round(textPoints + skillPoints + bonus)));
    const match = {score, matched: matched.slice(0, 6), missing};
    results.set(doc.job.job_hash, match);

    // The legacy sort includes company, location, domain and mode. They aren't role skills.
    const role = affirmedRoleText(doc.job);
    const skills = extractSkills(role);
    const words = tokenize(role);
    shared.sort((a, b) => b.weight - a.weight);
    pageRanks.set(doc.job, {
      match, docCount, textPoints, skillPoints, bonus, hits: matched.length, total: doc.skills.size,
      other: [...doc.skills].filter(s => !skills.has(s)),
      terms: shared.slice(0, 4).map(item => item.term),
      role: {
        matched: matched.filter(s => skills.has(s)),
        missing: missing.filter(s => skills.has(s)),
        words: shared.filter(item => words.has(item.term)).slice(0, 3).map(item => item.term),
      },
    });
  }
  return results;
}

export function renderMatchSummary(job, matchInfo) {
  if (!job || !matchInfo || !roleFields(job).length || !(S.resumeTokens?.size || S.resumeSkills.size)) return '';
  const rank = pageRanks.get(job);
  const {matched = [], missing = [], words = []} = rank?.match === matchInfo ? rank.role : matchInfo;
  const terms = matched.length ? matched : words.length ? words : missing;
  if (!terms.length) return '';
  const label = matched.length ? 'Shared skill terms' : words.length ? 'Shared words' : 'Not in resume text';
  return `<button type="button" class="match-summary" data-command="prepare" aria-haspopup="dialog">
    <span class="sr-only">Local resume comparison for ${esc(job.title)}:</span>
    <span class="score-badge sb-good">${label}</span> ${esc(terms.slice(0, 3).join(', '))}
    <span>${esc(roleScope(job))} · Explain &amp; prepare</span></button>`;
}

export function renderRankExplanation(job) {
  const rank = pageRanks.get(job);
  if (!rank || !(S.resumeTokens?.size || S.resumeSkills.size)) return '';
  const {match, role, textPoints, skillPoints, bonus, hits, total, terms, other, docCount} = rank;
  const hasOverlap = role.matched.length || role.words.length;
  return `<details class="match-rank">
    <summary>${hasOverlap ? `Why ${match.score} keyword points` : 'How the page is ranked'}</summary>
    <p>Local ordering, not a percentage or hiring prediction. Listings scored together: ${docCount}.
      Title, department, snippet, company, domain, location and work mode all count. Dates and Scout preferences give no bonus.</p>
    <p><strong>Text: ${textPoints.toFixed(1)} of 68.</strong> TF-IDF cosine similarity rewards shared words, especially ones rare on this page.
      ${terms.length ? `Top shared words: ${esc(terms.join(', '))}.` : 'No shared words detected.'}</p>
    <p><strong>Skill terms: ${skillPoints.toFixed(1)} of 48.</strong> ${total ? `${hits} of ${total} recognized terms in the listing also occur in the resume, counting aliases.` : 'No recognized terms in the listing.'}
      ${other.length ? `Outside the role text: ${esc(other.join(', '))}. These affect ranking only.` : ''}</p>
    <p><strong>Bonus: ${bonus} of 12.</strong> Three points per shared skill term. The sum is rounded and limited to 5–99.
      Even no overlap gets 5 for sorting; that says nothing about fit.</p>
  </details>`;
}

export function closeSearchAlert({keepSkills = false} = {}) {
  const box = document.getElementById('searchAlert');
  if (box.hidden || (keepSkills && box.dataset.skills === 'true')) return;
  box.hidden = true;
  document.querySelector('.alert-toggle')?.setAttribute('aria-expanded', 'false');
}

export function showSearchAlert(skills = false) {
  const form = searchAlertForm;
  if (!form) return toast('Email alerts require a live index.');
  if (!skills && !searchAlertSupported()) {
    closeSearchAlert();
    document.getElementById('filtersPanel').open = false;
    document.getElementById('savedSearchStatus').textContent = alertLimit;
    document.querySelector('.alert-toggle').focus();
    return;
  }
  const box = document.getElementById('searchAlert');
  if (!skills && (document.querySelector('.search-form.check-form') || /:\/\/|\bwww\.|\b[\w-]+\.[a-z]{2,}\//i.test(S.q))) {
    toast('Use job keywords rather than a listing URL for email alerts.');
    return;
  }
  const query = skills ? [...S.resumeSkills].sort((a,b) =>
    (S.resumeTokens.get(b) || 0) - (S.resumeTokens.get(a) || 0)).slice(0, 3).join(', ') : S.q.trim();
  const company = skills ? '' : S.company;
  const loc = skills ? '' : S.loc;
  if (!query && !company && !loc) {
    document.getElementById('searchInput').focus();
    toast('Enter a search or choose a location or company for your alert.');
    return;
  }
  form.dataset.scope = query ? 'query' : company ? 'company' : 'region';
  form.dataset.value = query || company || loc;
  form.dataset.company = company;
  form.dataset.loc = loc;
  form.querySelector('strong').textContent = (skills ? 'Email matches for any of these skills: ' : 'Email new ≤72h matches: ') +
    [query, company, loc].filter(Boolean).join(' · ');
  form.querySelector('[role=status]').textContent = '';
  box.dataset.skills = String(skills);
  box.hidden = false;
  document.querySelector('.alert-toggle').setAttribute('aria-expanded','true');
  form.elements.email.focus();
}

export function readiness(items, matches) {
  if (!S.resumeText) return '';
  if (!(S.resumeTokens?.size || S.resumeSkills.size)) {
    return '<div class="readiness">No comparable keywords detected. Check your extracted resume text before comparing roles.</div>';
  }
  const fresh = items.filter(j => !isExampleJob(j) && hasAtsDate(j) && listingAge(j) !== null &&
    listingAge(j) <= 7 && !j.age_clamped && ['FRESH','ACTIVE'].includes(j.freshness_tier));
  const missing = new Map();
  let count = 0;
  for (const job of fresh) {
    const match = pageRanks.get(job)?.role || matches.get(job.job_hash);
    if (match?.matched.length) count++;
    for (const skill of match?.missing || []) missing.set(skill, (missing.get(skill) || 0) + 1);
  }
  const top = [...missing].sort((a,b) => b[1]-a[1])[0]?.[0];
  const text = `${S.resumeSkills.size} skills detected locally · ${count} fresh ≤7d matches among ${fresh.length} fresh roles on this page` +
    (top ? ` · Listed but not found in resume text: ${top} (${missing.get(top)} ${missing.get(top) === 1 ? 'role' : 'roles'})` : '');
  return `<div class="readiness"><strong>${esc(text)}</strong><br>
    <span>Matches here share a skill keyword in the title, department or snippet. A missing mention is not a skill gap.</span><br>
    ${searchAlertForm && S.resumeSkills.size ? '<button class="text-action" data-skills-alert>Email me ≤72h matches for my top skills</button>' : ''}
    <button class="text-action" data-gap="${esc(text)}">Copy Skill-Gap Snapshot</button></div>`;
}

export async function parseResumeFileClientSide(file) {
  const name = (file.name || '').toLowerCase();
  if (name.endsWith('.pdf') || file.type === 'application/pdf') return readResumePdf(file);
  if (name.endsWith('.txt') || name.endsWith('.md') || file.type?.startsWith('text/')) return file.text();
  throw new Error('Choose a PDF, TXT or Markdown file. Paste your resume text instead if needed.');
}
