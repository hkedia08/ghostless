import { LS_KEYS, S, SKILL_ALIASES, SKILL_LEXICON, STOPWORDS, esc, pingEvent, toast } from './core.js';
import { hasAtsDate, isExampleJob, listingAge } from './feeds-metrics.js';

/* ---- 100% Client-Side Resume Matcher (TF-IDF + Curated Skill Overlap + Pure-JS PDF Parser) ---- */
function tokenize(text) {
  const words = String(text || '').toLowerCase().match(/[a-z][a-z0-9+#.-]{1,}/g) || [];
  const freq = new Map();
  for (const w of words) {
    const clean = w.replace(/^[.-]+|[.-]+$/g, '');
    if (clean.length < 2 || STOPWORDS.has(clean)) continue;
    freq.set(clean, (freq.get(clean) || 0) + 1);
  }
  return freq;
}

export function extractSkills(text) {
  const low = ' ' + String(text || '').toLowerCase() + ' ';
  const found = new Set();
  for (const sk of SKILL_LEXICON) {
    const escaped = sk.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const re = new RegExp(`(^|[^a-z0-9+#.])${escaped}($|[^a-z0-9+#])`, 'i');
    if (re.test(low)) {
      found.add(SKILL_ALIASES[sk] || sk);
    }
  }
  return found;
}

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
    const blob = `${j.title || ''} ${j.department || ''} ${j.domain || ''} ${j.description_snippet || ''} ${j.company_name || ''} ${j.location || ''} ${j.work_mode || ''}`;
    const tf = tokenize(blob);
    const skills = extractSkills(blob);
    for (const term of tf.keys()) df.set(term, (df.get(term) || 0) + 1);
    return { job: j, tf, skills };
  });

  const results = new Map();
  for (const doc of jobDocs) {
    // Cosine TF-IDF similarity
    let dot = 0, normA = 0, normB = 0;
    for (const [term, count] of S.resumeTokens.entries()) {
      const idf = Math.log((docCount + 2) / ((df.get(term) || 0) + 1)) + 1;
      const wa = (1 + Math.log(count)) * idf;
      normA += wa * wa;
      const jb = doc.tf.get(term);
      if (jb) {
        const wb = (1 + Math.log(jb)) * idf;
        dot += wa * wb;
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

    // Blended 0-100 score: rewards skill overlap + TF-IDF cosine + freshness
    const raw = (cosine * 68) + (skillRatio * 48) + Math.min(12, matched.length * 3);
    const pct = Math.max(5, Math.min(99, Math.round(raw)));
    results.set(doc.job.job_hash, {
      score: pct,
      matched: matched.slice(0, 6),
      missing,
    });
  }
  return results;
}

export function closeSearchAlert({keepSkills = false} = {}) {
  const box = document.getElementById('searchAlert');
  if (box.hidden || (keepSkills && box.dataset.skills === 'true')) return;
  box.hidden = true;
  document.querySelector('.alert-toggle')?.setAttribute('aria-expanded', 'false');
}

export function showSearchAlert(skills = false) {
  const box = document.getElementById('searchAlert');
  const form = box.querySelector('form');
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
  const fresh = items.filter(j => !isExampleJob(j) && hasAtsDate(j) && listingAge(j) !== null &&
    listingAge(j) <= 7 && ['FRESH','ACTIVE'].includes(j.freshness_tier));
  const missing = new Map();
  let count = 0;
  for (const job of fresh) {
    const match = matches.get(job.job_hash);
    if (match.matched.length) count++;
    for (const skill of match.missing) missing.set(skill, (missing.get(skill) || 0) + 1);
  }
  const top = [...missing].sort((a,b) => b[1]-a[1])[0]?.[0];
  const text = `${S.resumeSkills.size} skills detected locally · ${count} fresh ≤7d matches among ${fresh.length} fresh roles on this page` +
    (top ? ` · Top missing skill: ${top}` : '');
  return `<div class="readiness"><strong>${esc(text)}</strong><br>
    ${S.resumeSkills.size ? '<button class="text-action" data-skills-alert>Email me ≤72h matches for my top skills</button>' : ''}
    <button class="text-action" data-gap="${esc(text)}">Copy Skill-Gap Snapshot</button></div>`;
}

/* Pure-JS client-side PDF text extraction (zero uploads, zero external CDN) */
async function inflateBytes(bytes) {
  if (typeof DecompressionStream === 'undefined') return null;
  for (const fmt of ['deflate', 'deflate-raw']) {
    try {
      const ds = new DecompressionStream(fmt);
      const stream = new Blob([bytes]).stream().pipeThrough(ds);
      const buf = await new Response(stream).arrayBuffer();
      return new Uint8Array(buf);
    } catch {}
  }
  return null;
}

function extractPdfOperatorsText(str) {
  const chunks = [];
  // Match literal strings inside (...) Tj or [...] TJ
  const tjRe = /\(((?:\\.|[^\\()])*)\)\s*Tj/g;
  let m;
  while ((m = tjRe.exec(str)) !== null) {
    chunks.push(m[1].replace(/\\([()\\])/g, '$1').replace(/\\n|\\r|\\t/g, ' '));
  }
  const arrRe = /\[([^\]]*)\]\s*TJ/g;
  while ((m = arrRe.exec(str)) !== null) {
    const inner = m[1];
    const partRe = /\(((?:\\.|[^\\()])*)\)/g;
    let pm;
    const parts = [];
    while ((pm = partRe.exec(inner)) !== null) {
      parts.push(pm[1].replace(/\\([()\\])/g, '$1'));
    }
    if (parts.length) chunks.push(parts.join(''));
  }
  return chunks.join(' ');
}

export async function parseResumeFileClientSide(file) {
  const name = (file.name || '').toLowerCase();
  if (name.endsWith('.txt') || name.endsWith('.md') || file.type.startsWith('text/')) {
    return await file.text();
  }
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  const latin1 = new TextDecoder('latin1').decode(bytes);
  const collected = [];

  // 1. Scan uncompressed text operators
  const direct = extractPdfOperatorsText(latin1);
  if (direct.trim().length > 30) collected.push(direct);

  // 2. Scan FlateDecode streams
  let pos = 0;
  let streamsChecked = 0;
  while (streamsChecked < 60) {
    const sIdx = latin1.indexOf('stream', pos);
    if (sIdx === -1) break;
    let start = sIdx + 6;
    if (latin1[start] === '\r' && latin1[start + 1] === '\n') start += 2;
    else if (latin1[start] === '\n' || latin1[start] === '\r') start += 1;
    const eIdx = latin1.indexOf('endstream', start);
    if (eIdx === -1) break;
    pos = eIdx + 9;
    streamsChecked++;
    if (eIdx - start > 4 && eIdx - start < 2_000_000) {
      const header = latin1.slice(latin1.lastIndexOf('obj', sIdx) + 3, sIdx);
      const lengthMatch = header.match(/\/Length\s+(\d+)(\s+\d+\s+R\b)?/);
      const length = lengthMatch && !lengthMatch[2] ? Number(lengthMatch[1]) : 0;
      const hasLength = length > 0 && start + length <= eIdx;
      let end = hasLength ? start + length : eIdx;
      let inflated = await inflateBytes(bytes.subarray(start, end));
      // PDF's endstream delimiter can include an EOL outside the compressed data.
      if (!inflated && !hasLength) {
        if (bytes[end - 1] === 10) {
          end--;
          inflated = await inflateBytes(bytes.subarray(start, end));
        }
        if (!inflated && bytes[end - 1] === 13) {
          end--;
          inflated = await inflateBytes(bytes.subarray(start, end));
        }
      }
      if (inflated) {
        const text = new TextDecoder('latin1').decode(inflated);
        const extracted = extractPdfOperatorsText(text);
        if (extracted.trim().length > 10) collected.push(extracted);
      }
    }
  }

  const combined = collected.join('\n').replace(/[^\x20-\x7E\n]+/g, ' ').replace(/\s{2,}/g, ' ').trim();
  if (combined.length >= 40) return combined;
  throw new Error('Could not extract selectable text from this PDF (it may be scanned). Paste your resume text below instead.');
}
