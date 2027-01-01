import { S, esc, pingEvent, publicBase, safeUrl, toast } from './core.js';
import { discoveryParams, discoveryProblem, hideKeys } from './discovery.js';
import { renderHero, validSearchLength } from './search-ui.js';
import { renderMain } from './results.js';
import { dateLabel, listingDates, observationTime, timestampLabel, updateGap } from './timeline.js';

let pollTimer = null;
let pendingMetrics = null;

/* ---- URLs & Helpers ---- */
export function referrerUrl(company, location) {
  const city = String(location || '').split(',')[0].replace(/\(.*?\)/g, '').trim();
  const locPart = (city && !/remote|anywhere|global|worldwide/i.test(city)) ? ` ${city}` : '';
  const kw = `${company} software engineer OR recruiter${locPart}`;
  return `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(kw)}`;
}

export function recruiterUrl(company) {
  return `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(`${company} recruiter OR engineering manager`)}`;
}

function buildFilteredRssUrl() {
  const params = new URLSearchParams();
  if (S.q.trim()) params.set('q', S.q.trim());
  if (S.loc) params.set('loc', S.loc);
  if (S.company) params.set('company', S.company);
  params.set('freshness', S.freshness);
  for (const [key, value] of Object.entries(discoveryParams())) params.set(key, value);
  const qs = params.toString();
  return `${publicBase}/api/feed.xml${qs ? '?' + qs : ''}`;
}

export async function copyRssFeed() {
  const problem = discoveryProblem();
  if (problem) return toast(problem.message);
  if (!validSearchLength(S.q) || document.querySelector('.search-form.check-form')) {
    return toast('Use up to 10 search terms and 160 characters, not a job URL, for RSS.');
  }
  const url = buildFilteredRssUrl();
  try {
    await navigator.clipboard.writeText(url);
    toast(hideKeys.some(key => S[key]) ? 'RSS link copied. Browser-only hiding does not apply to this feed.'
      : 'Filtered RSS feed URL copied — paste into Feedly, Slack, or any RSS reader');
  } catch {
    toast(url);
  }
  pingEvent('rss_fetch');
}

export function isExampleJob(job) {
  return S.mode === 'demo' || job.is_synthetic === 1 || job.is_synthetic === true ||
    /[?&]ghostless_seed=/i.test(job.url || '') || /^https:\/\/example\.com\/demo-jobs\//i.test(job.url || '');
}

export function listingAge(job) {
  return job.date_known !== 0 && Number.isFinite(job.days_open) && job.days_open >= 0 ? job.days_open : null;
}

export function hasAtsDate(job, dates = listingDates(job)) {
  return dates.published !== null || dates.updated !== null || (job.ats_type === 'workday' && listingAge(job) !== null);
}

export function freshnessExplanation(job) {
  if (isExampleJob(job)) return 'Illustrative example, not a confirmed opening. Dates and salary are synthetic.';
  const days = listingAge(job);
  const {published, updated} = listingDates(job);
  if (job.age_clamped && days !== null) return `At least ${days} days old, based on Workday's age label and Ghostless sightings of this listing. Exact publication date unknown.`;
  if (published === null && updated !== null) return 'Age is based on an update, not the original publication date.';
  if (published === null && job.ats_type === 'workday' && days !== null) return `Workday relative age: ${days} day(s). Exact publication date unknown.`;
  if (published === null) return 'No publication date available; listing age is unknown.';
  const source = days === null ? 'ATS date available; listing age unknown.' : `Age signal: ${days} day(s) from an ATS date.`;
  const flag = job.freshness_tier === 'GHOST'
    ? ' Older than 45 days or updated 21+ days after publication; not proof of a repost.'
    : job.freshness_tier === 'AGING' ? ' Older date (22-45 days).' : ' ATS dates can change; a recent date does not confirm active hiring.';
  return source + flag;
}

export function disclosedPay(job) {
  if (isExampleJob(job) || typeof job.salary_text !== 'string') return '';
  const text = job.salary_text.trim();
  return /^(?:-|n\/a|unknown|not (?:listed|disclosed|provided))$/i.test(text) ? '' : text;
}

export function isExcerpt(text, limit) {
  return [...text].length >= limit || /\.{3}|…/.test(text);
}

export function paySummary(job) {
  const pay = disclosedPay(job);
  if (!pay) return '';
  const label = isExcerpt(job.salary_text, 60) ? 'Pay excerpt' :
    /\b(equity|rsus?|stock|options|bonus|commission)\b/i.test(pay) ? 'Posted compensation' : 'Posted salary';
  return `${label}: ${pay}`;
}

export function salaryLabel(job, detail = false) {
  const summary = paySummary(job);
  if (summary) return `<span class="tag t-sal">${esc(summary)}</span>`;
  return detail && !isExampleJob(job) ? '<span class="xray-no-pay">Salary and equity not shown in this feed</span>' : '';
}

export function displayLocation(value) {
  return String(value || '').split(',').filter(part => !['', 'blank'].includes(part.trim().toLowerCase())).join(',').trim();
}

export function employerContext(job) {
  const text = value => typeof value === 'string' ? value.trim() : '';
  const rows = [['Employer industry', text(job.domain)], ['Department', text(job.department)]].filter(([, value]) => value);
  if (!rows.length) return '';
  return `<dl class="employer-context" aria-label="Listing context, not job requirements">${rows.map(([label, value]) =>
    `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>`;
}

export function locationLabel(job) {
  const mode = S.view === 'tracker' ? '' : job.work_mode;
  const location = String(job.location || '');
  const suffix = ` (${mode})`;
  const place = mode && location.toLowerCase().endsWith(suffix.toLowerCase()) ? location.slice(0, -suffix.length) : location;
  const showMode = mode && !/\b(?:remote|hybrid)\b/i.test(place);
  return `<span class="meta-item">${esc(displayLocation(place) || 'Location not listed')}</span>
    ${showMode ? `<span class="badge work-mode" title="Inferred from listing text; confirm with the employer">${esc(mode)}</span>` : ''}`;
}

export function monogram(name) {
  // Match the public directory's local office glyph, not a guessed brand or remote logo.
  let hue = 0;
  for (const char of name) hue = (31 * hue + char.codePointAt(0)) % 360;
  return `<span class="monogram company-avatar" aria-hidden="true" style="--employer-hue:${hue}"></span>`;
}

export function atsLabel(type) {
  return {greenhouse:'Greenhouse', ashby:'Ashby', lever:'Lever', smartrecruiters:'SmartRecruiters', workday:'Workday'}[type] || type || 'Company ATS';
}

export function companySourceLabel(company) {
  if (company.check_status === 'link_only') return 'Careers link only';
  const source = atsLabel(company.ats_type);
  if (company.check_status === 'skipped') return `${source} · Check skipped`;
  if (company.check_status === 'failed' || company.fail_streak > 0) return `${source} · Check failed`;
  if (company.check_status === 'partial_error') return `${source} · Partial check stopped early`;
  return company.truncated || company.check_status === 'partial' ? `${source} · Partial feed` : source;
}

const careers = new Map(Object.entries(JSON.parse(document.querySelector('meta[name="ghostless-careers"]')?.content || '{}')));

export function workdayReference(job) {
  if (job.ats_type !== 'workday' || typeof job.url !== 'string') return '';
  return job.url.match(/_([A-Za-z0-9][A-Za-z0-9.-]{0,79})(?:\/apply)?$/)?.[1] || '';
}

// Mirror RETAINED_SQL. A saved copy has no current board check, even if it was fresh when saved.
export function earlierListing(job) {
  if (S.view === 'tracker' && S.mode === 'live_index') return 'saved';
  if (job.source_check_status === 'link_only' || job.source_check_status === 'skipped') return job.source_check_status;
  if (job.source_fail_streak > 0 || (!job.source_truncated && job.source_health_ok === 0)) return 'failed';
  if (job.source_window_unknown || (['workday', 'smartrecruiters'].includes(job.ats_type) && job.source_truncated &&
      job.source_retained == null && job.last_seen_at === job.source_last_checked_at)) return 'unconfirmed';
  if (job.source_truncated && (job.source_retained || job.last_seen_at !== job.source_last_checked_at)) return 'missed';
  if (job.source_retained) return 'retained';
  const checked = observationTime(job.source_last_checked_at);
  if (checked === null || observationTime(job.last_seen_at, checked) === null ||
      (job.source_truncated ? job.source_retained !== 0 || job.source_fail_streak !== 0 : job.source_health_ok !== 1)) return 'unknown';
  return '';
}

export function listingLinks(job) {
  if (isExampleJob(job)) return {};
  const board = careers.get(job.company_name);
  const workday = job.ats_type === 'workday';
  const prior = earlierListing(job);
  const link = safeUrl(job.url);
  const specific = link && (!board || (workday ? job.url.startsWith(board + '/job/')
    : job.url.replace(/\/+$/, '') !== board.replace(/\/+$/, '')));
  const href = specific ? link : '';
  const reference = href ? workdayReference(job) : '';
  const search = board && safeUrl(board);
  const fallback = search && (workday || prior || !href)
    ? `<a class="career-link" href="${search}" target="_blank" rel="noopener noreferrer nofollow">Search ${esc(job.company_name)} careers <span aria-hidden="true">↗</span><span class="sr-only"> (opens in a new tab)</span></a>` : '';
  return {href, reference, fallback, review: !!prior || !href, label: prior === 'saved' ? 'Try saved link' : 'Try original link'};
}

export function sourceCheckNote(job, compact = false) {
  if (isExampleJob(job)) return '';
  const previous = earlierListing(job);
  if (previous === 'saved') return compact ? 'Saved copy · check availability' : 'Saved copy. The employer’s page may have changed.';
  if (previous === 'skipped') return compact ? 'Check skipped · availability unconfirmed' : 'Source check skipped during cooldown. This is an earlier observation, not a confirmed opening.';
  if (previous === 'link_only') return compact ? 'Careers link only' : 'Automatic checks unavailable. Search the employer’s careers page for current roles.';
  if (previous === 'failed') {
    return compact ? 'Source check failed · not known closed' : 'Latest source check failed; availability is unconfirmed, not known closed.';
  }
  if (previous === 'unconfirmed') {
    return compact ? 'Partial check · availability unconfirmed' : 'Unable to confirm this listing in the latest partial check. Availability is unconfirmed.';
  }
  if (previous === 'missed') {
    return compact ? 'Not seen in latest partial check' : 'Not seen in the latest partial check. Availability is unconfirmed, not known closed.';
  }
  if (previous === 'retained') return 'Earlier observation · availability unconfirmed';
  if (previous === 'unknown') return 'Source verification unavailable · confirm with the employer';
  if (job.source_truncated) {
    if (job.source_check_status === 'partial_error' && !compact) return 'Partial feed coverage. This listing was seen before the check stopped early.';
    return compact ? 'Partial feed coverage' : 'Partial feed coverage. This listing was seen, but the sample can miss other roles.';
  }
  return '';
}

export function sourceCheckExplanation(job, includeStatus = true) {
  if (isExampleJob(job)) return '';
  const prior = earlierListing(job);
  const seen = observationTime(job.last_seen_at);
  const checked = observationTime(job.source_last_checked_at);
  const label = prior === 'unconfirmed' ? 'Last recorded time' : prior ? 'Last seen in employer feed' : 'Last successful verification';
  const facts = [`${label}: ${timestampLabel(seen)}.`];
  if (prior !== 'saved' && (prior || checked !== seen)) facts.push(`Latest board attempt: ${timestampLabel(checked)}.`);
  if (includeStatus) facts.push(sourceCheckNote(job) || 'A feed observation is not a hiring guarantee.');
  return facts.join(' ');
}

function freshnessPercent(tier, days) {
  if (tier === 'GHOST' || days > 45) return 12;
  if (tier === 'FRESH') return [100, 92, 87, 82][days] ?? 82;
  if (tier === 'ACTIVE') return 75 - Math.max(0, Math.min(17, days - 4)) * 20 / 17;
  return 45 - Math.max(0, days - 22) * 20 / 23;
}

function positiveCount(value) {
  return Number.isSafeInteger(value) && value > 0;
}

export function historySignals(job) {
  if (isExampleJob(job)) return '';
  const signals = [];
  if (positiveCount(job.reappearance_count)) signals.push(`Same ID reappeared ${job.reappearance_count}×`);
  const matches = job.lineage_repost_count;
  if (positiveCount(matches)) signals.push(`Possible repost · ${matches} earlier ${matches === 1 ? 'match' : 'matches'}`);
  if (!signals.length && positiveCount(job.relisted_count)) signals.push(`Possible return or repost · ${job.relisted_count}×`);
  return signals.join(' · ');
}

export function observationHistory(job, compact = false) {
  if (isExampleJob(job)) return '';
  if (compact) {
    const notes = [];
    if (positiveCount(job.observed_days) && (job.observed_days > 45 ||
        (job.days_open != null && job.observed_days > job.days_open + 14))) {
      const first = observationTime(job.lineage_first_seen_at || job.first_seen_at);
      if (first !== null) notes.push(`${job.lineage_first_seen_at ? 'Earlier match' : 'First seen'} ${dateLabel(first)}`);
    }
    if (positiveCount(job.relisted_count)) {
      notes.push(job.reappearance_count === job.relisted_count
        ? `Reappeared ${job.reappearance_count}×` : `Relisted ${job.relisted_count}× (signal)`);
    }
    return notes.length ? `<span class="badge fx-refreshed" title="Same ID returned or an earlier title and location matched. Not proof of a repost.">${notes.join(' · ')}</span>` : '';
  }
  const {first, seen} = listingDates(job);
  const match = observationTime(job.lineage_first_seen_at, first ?? seen ?? Date.now());
  const signals = historySignals(job);
  const notes = [sourceCheckExplanation(job, false), `First seen by Ghostless: ${timestampLabel(first)} for this listing ID, not the employer’s posting date.`];
  if (positiveCount(job.reappearance_count)) notes.push('The same ID returned after an absence from a complete feed.');
  if (positiveCount(job.lineage_repost_count)) {
    notes.push(`A matching title and location appeared under another ID within 90 days of a disappearance. Earliest match: ${dateLabel(match)}. It may be a different role.`);
  }
  const updates = [];
  if (positiveCount(job.updated_at_changes)) updates.push(`ATS timestamp advances of at least 24h: ${job.updated_at_changes}.`);
  if (positiveCount(job.repost_count)) updates.push(`Update signals at least 7 days after posting or a previous update: ${job.repost_count}.`);
  notes.push([freshnessExplanation(job), ...updates].join(' '));
  if (!earlierListing(job) && !job.source_truncated && Number.isFinite(job.company_median_close_days) && job.company_median_close_days >= 0) {
    notes.push(`Company median from first observation to disappearance: ${job.company_median_close_days}d (90-day sample).`);
  }
  notes.push('ATS updates can be edits or syncs, not reposts. A disappearance is not a hire or proof of closure.');
  return `<details class="xray-details history-note"><summary>${esc(signals || 'Source & history details')}</summary>
    ${notes.map(note => `<p>${esc(note)}</p>`).join('')}</details>`;
}

export function freshnessBadge(job, meter = false) {
  if (isExampleJob(job)) return '<span class="tag t-neutral">EXAMPLE · Not a confirmed opening</span>';
  const days = listingAge(job);
  const dates = listingDates(job);
  const {published, updated, seen} = dates;
  const gap = updateGap(published, updated);
  const tier = job.freshness_tier;
  if (days === null || !hasAtsDate(job, dates) || !['FRESH','ACTIVE','AGING','GHOST'].includes(tier)) {
    return '<span class="badge signal fx-unknown">AGE UNKNOWN</span>';
  }
  const prior = earlierListing(job);
  if (prior === 'unknown' && job.job_hash) {
    return '<span class="badge signal fx-unknown">NOT VERIFIED</span>';
  }
  if (prior && prior !== 'unknown') {
    const label = prior === 'unconfirmed' ? 'Last recorded' : 'Last seen';
    return `<span class="badge signal fx-unknown">${seen === null ? 'EARLIER LISTING' : `${label} · ${dateLabel(seen)}`}</span>`;
  }
  if (published === null && (updated !== null || job.ats_type === 'workday')) {
    const label = updated !== null ? `UPDATE ONLY · ${dateLabel(updated)}`
      : job.age_clamped ? `MINIMUM · ${days}+d`
      : days ? `${tier === 'GHOST' ? 'OLDER' : tier} · ${days}d relative`
      : seen !== null ? `Same-day label · ${dateLabel(seen)}` : 'Relative age only';
    return `<span class="badge signal fx-unknown" title="${esc(freshnessExplanation(job))}">${esc(label)}</span>`;
  }
  const refreshed = tier === 'GHOST' && days <= 45 && gap >= 21;
  const label = refreshed ? 'REFRESHED' : tier === 'GHOST' ? (days > 45 ? 'OLDER' : 'FLAGGED') : tier;
  const cls = refreshed ? 'fx-refreshed' : `fx-${tier.toLowerCase()}`;
  const repost = gap >= 21 || positiveCount(job.repost_count)
    ? `<span class="badge fx-refreshed">${gap > 0 ? `Updated +${gap}d after publish` : `${job.repost_count} update signal(s)`}</span>`
    : '';
  const bar = meter ? `<span class="age-meter ${cls}" aria-hidden="true" title="Freshness signal · fuller means more recent">
    <i style="width:${freshnessPercent(tier, days)}%"></i></span>` : '';
  return `<span class="age-signal"><span class="badge signal ${cls}" title="${esc(freshnessExplanation(job))}">${label} · ${days}${job.age_clamped ? '+' : ''}d</span>${bar}</span>${repost}`;
}

export function gradeClass(g) {
  if (g === 'A+' || g === 'A') return 'g-a';
  if (g === 'B') return 'g-b';
  if (g === 'C') return 'g-c';
  if (g === 'D' || g === 'F') return 'g-f';
  return 'fx-unknown';
}

const coverage = document.querySelector('meta[name="ghostless-grade-limits"]');
const gradeLimits = new Map(Object.entries(JSON.parse(coverage?.content || '{}')));

export function indexGrade(company, generatedAt) {
  if (coverage?.dataset.snapshot !== generatedAt) return 'Reload for grade';
  return gradeLimits.get(company.slug) || company.health_grade;
}

/* ---- Data Loading ---- */
export function loadLiveMetrics({poll = false} = {}) {
  // A local or demo status write must read counts taken after the write.
  if (pendingMetrics && S.mode !== 'live_index') {
    return pendingMetrics.catch(() => {}).then(() => loadLiveMetrics());
  }
  if (!pendingMetrics) {
    clearTimeout(pollTimer);
    pendingMetrics = refreshLiveMetrics(poll).finally(() => { pendingMetrics = null; });
  }
  return pendingMetrics;
}

async function refreshLiveMetrics(poll) {
  const previous = S.liveMetrics;
  const response = await fetch('/api/stats/live?summary=true', {cache: 'no-store'});
  if (!response.ok) throw new Error('Index status request failed');
  const liveRes = await response.json();
  if (poll && document.hidden) {
    await new Promise(resolve => document.addEventListener('visibilitychange', resolve, {once: true}));
  }
  S.liveMetrics = liveRes;
  S.stats = liveRes;
  S.mode = liveRes.mode || S.mode;

  document.getElementById('cnt-jobs').textContent = (liveRes.active_jobs ?? 0).toLocaleString();
  document.getElementById('cnt-comps').textContent = (liveRes.companies ?? 0).toLocaleString();
  document.getElementById('cnt-ghost').textContent = (liveRes.ghost_jobs ?? 0).toLocaleString();

  const dot = document.getElementById('liveDot');
  const note = document.getElementById('liveNote');
  const idx = liveRes.indexing || {};

  if (S.mode === 'live_index') {
    if (idx.running) {
      dot.classList.add('warming');
      note.textContent = `Indexing employers… ${idx.boards_done || 0}/${idx.boards_total || liveRes.companies}`;
    } else {
      dot.classList.remove('warming');
      const liveCount = liveRes.companies_indexed ?? liveRes.companies;
      note.textContent = liveRes.active_jobs
        ? `Index · Employers: ${liveCount} · Listings: ${liveRes.active_jobs.toLocaleString()}`
        : 'Live listings unavailable';
    }
  } else if (S.mode === 'demo') {
    dot.classList.remove('warming');
    note.textContent = `Demo Sandbox · ${liveRes.companies} ATS`;
  } else {
    dot.classList.remove('warming');
    note.textContent = `Local Radar · ${liveRes.api_companies ?? liveRes.companies} APIs`;
  }

  renderHero();
  // A completed crawl can replace listings without changing the total.
  if (poll && (!idx.running || liveRes.active_jobs !== previous.active_jobs || liveRes.index_state !== previous.index_state)) {
    await loadCompanyOptions();
    if (S.view === 'jobs' || S.view === 'ghost-index') await renderMain();
  }
  if (S.mode === 'live_index' && idx.running && !document.hidden) {
    pollTimer = setTimeout(pollWarmup, liveRes.active_jobs ? 15000 : 5000);
  }
}

function pollWarmup() {
  clearTimeout(pollTimer);
  if (document.hidden || pendingMetrics || S.mode !== 'live_index' || !S.liveMetrics?.indexing?.running) return;
  loadLiveMetrics({poll: true}).catch(() => {
    document.getElementById('liveNote').textContent = 'Index status unavailable';
    toast('Index status could not be refreshed. Check again to retry.');
  });
}

document.addEventListener('visibilitychange', pollWarmup);

export async function loadCompanyOptions() {
  try {
    const response = await fetch('/api/companies?has_jobs=true&page_size=500&picker=true', {
      cache: S.liveMetrics ? 'no-cache' : 'default',
    });
    if (!response.ok) throw new Error('Company filters request failed');
    const res = await response.json();
    S.companyOptions = (res.items || []).map(c => ({ name: c.name, jobs: c.jobs_found }));
    for (const item of res.items || []) {
      if (!careers.has(item.name) && safeUrl(item.career_url) && item.career_url.startsWith('https://')) {
        careers.set(item.name, item.career_url);
      }
    }
    const sel = document.getElementById('companySelect');
    if (sel) {
      sel.innerHTML = `<option value="">All Companies (${S.companyOptions.length})</option>` +
        (S.company && !S.companyOptions.some(c => c.name === S.company) ? `<option value="${esc(S.company)}" selected>${esc(S.company)} (saved filter)</option>` : '') +
        S.companyOptions.map(c => `<option value="${esc(c.name)}" ${S.company === c.name ? 'selected' : ''}>${esc(c.name)} (${c.jobs})</option>`).join('');
    }
  } catch { toast('Company filters could not be refreshed. Existing filters were kept.'); }
}
