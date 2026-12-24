import { S, esc, pingEvent, publicBase, safeUrl, toast } from './core.js';
import { renderHero } from './search-ui.js';
import { renderMain } from './results.js';
import { atsTime, dateLabel, updateGap } from './timeline.js';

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
  const qs = params.toString();
  return `${publicBase}/api/feed.xml${qs ? '?' + qs : ''}`;
}

export async function copyRssFeed() {
  const url = buildFilteredRssUrl();
  try {
    await navigator.clipboard.writeText(url);
    toast('Filtered RSS feed URL copied — paste into Feedly, Slack, or any RSS reader');
  } catch {
    toast(url);
  }
  pingEvent('rss_fetch');
}

export function isExampleJob(job) {
  return S.mode === 'demo' || /[?&]ghostless_seed=/.test(job.url || '') || /^https:\/\/example\.com\/demo-jobs\//.test(job.url || '');
}

export function listingAge(job) {
  return job.date_known !== 0 && Number.isFinite(job.days_open) && job.days_open >= 0 ? job.days_open : null;
}

export function hasAtsDate(job) {
  if (job.ats_type === 'workday' && listingAge(job) !== null) return true;
  return job.date_known !== 0 && [job.first_published_at, job.updated_at, job.posted_at].some(
    value => atsTime(value) !== null
  );
}

export function freshnessExplanation(job) {
  if (isExampleJob(job)) return 'Illustrative example, not a confirmed opening. Dates and salary are synthetic.';
  const days = listingAge(job);
  if (job.age_clamped && days !== null) return `At least ${days} days old, based on Workday's lower bound and subsequent observations. Exact publication date unknown.`;
  if (atsTime(job.first_published_at) === null && atsTime(job.updated_at) !== null) return 'Age is based on an update, not the original publication date.';
  if (job.ats_type === 'workday' && !job.first_published_at && days !== null) return `Workday relative age: ${days} day(s). Exact publication date unknown.`;
  if (!hasAtsDate(job)) {
    return job.first_seen_at ? 'ATS publication date unavailable. First indexed ' + job.first_seen_at.slice(0, 10) + '; original listing age is unknown.' : 'No publication date available; listing age is unknown.';
  }
  const source = days === null ? 'ATS date available; listing age unknown.' : `Age signal: ${days} day(s) from an ATS date.`;
  const flag = job.freshness_tier === 'GHOST'
    ? ' Older than 45 days or updated 21+ days after publication; possible stale or reposted listing, not proof.'
    : job.freshness_tier === 'AGING' ? ' Older date (22-45 days).' : ' ATS dates can change; a recent date does not confirm active hiring.';
  return source + flag + ((job.repost_count || 0) > 0 ? ` ${job.repost_count} update signal(s) observed, not confirmed reposts.` : '');
}

export function salaryLabel(job) {
  return !isExampleJob(job) && job.salary_text ? `<span class="tag t-sal">Posted salary: ${esc(job.salary_text)}</span>` : '';
}

export function displayLocation(value) {
  return String(value || '').split(',').filter(part => !['', 'blank'].includes(part.trim().toLowerCase())).join(',').trim();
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
  const letters = (name.match(/[\p{L}\p{N}]+/gu) || []).slice(0, 2).map(w => [...w][0]).join('').toUpperCase();
  return `<span class="monogram company-avatar" aria-hidden="true">${esc(letters || '•')}</span>`;
}

export function atsLabel(type) {
  return {greenhouse:'Greenhouse', ashby:'Ashby', lever:'Lever', smartrecruiters:'SmartRecruiters', workday:'Workday'}[type] || type || 'Company ATS';
}

const careers = new Map(Object.entries(JSON.parse(document.querySelector('meta[name="ghostless-careers"]')?.content || '{}')));

export function workdayReference(job) {
  if (job.ats_type !== 'workday' || typeof job.url !== 'string') return '';
  return job.url.match(/_([A-Za-z0-9][A-Za-z0-9.-]{0,79})(?:\/apply)?$/)?.[1] || '';
}

// Mirror RETAINED_SQL. A saved copy has no current board check, even if it was fresh when saved.
export function earlierListing(job) {
  if (S.view === 'tracker' && S.mode === 'live_index') return 'saved';
  if (job.source_fail_streak > 0 || (!job.source_truncated && job.source_health_ok === 0)) return 'failed';
  if (job.source_window_unknown || (job.ats_type === 'workday' && job.source_truncated &&
      job.source_retained == null && job.last_seen_at === job.source_last_checked_at)) return 'unconfirmed';
  if (job.source_truncated && (job.source_retained === 1 || job.last_seen_at !== job.source_last_checked_at ||
      atsTime(job.last_seen_at) === null)) return 'missed';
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
    ? `<a class="career-link" href="${search}" target="_blank" rel="noopener noreferrer nofollow">Search ${esc(job.company_name)} careers ↗</a>` : '';
  return {href, reference, fallback, review: !!prior || !href, label: prior === 'saved' ? 'Try saved link' : 'Try original link'};
}

export function sourceCheckNote(job, compact = false) {
  if (isExampleJob(job)) return '';
  const previous = earlierListing(job);
  if (previous === 'saved') return compact ? 'Saved copy · check availability' : 'Saved copy. The employer’s page may have changed.';
  if (previous === 'failed') {
    return compact ? 'Source check failed · not known closed' : 'Latest source check failed; availability is unconfirmed, not known closed.';
  }
  if (previous === 'unconfirmed') {
    return compact ? 'Partial check · availability unconfirmed' : 'Unable to confirm this listing in the latest partial check. Availability is unconfirmed.';
  }
  if (previous === 'missed') {
    return compact ? 'Not seen in latest partial check' : 'Not seen in the latest partial check. Availability is unconfirmed, not known closed.';
  }
  if (job.source_truncated) {
    return compact ? 'Partial feed coverage' : 'Partial feed coverage. Confirm availability with the employer.';
  }
  return '';
}

export function sourceCheckExplanation(job, includeStatus = true) {
  if (isExampleJob(job)) return '';
  const seen = Date.parse(job.last_seen_at || '');
  const checked = Number.isFinite(seen)
    ? 'Last seen in employer feed: ' + new Date(seen).toISOString().replace('T', ' ').replace('.000Z', ' UTC') + '.'
    : 'Last successful source check unavailable.';
  return includeStatus ? checked + ' ' + (sourceCheckNote(job) || 'A feed observation is not a hiring guarantee.') : checked;
}

function freshnessPercent(tier, days) {
  if (tier === 'GHOST' || days > 45) return 12;
  if (tier === 'FRESH') return [100, 92, 87, 82][days] ?? 82;
  if (tier === 'ACTIVE') return 75 - Math.max(0, Math.min(17, days - 4)) * 20 / 17;
  return 45 - Math.max(0, days - 22) * 20 / 23;
}

export function observationHistory(job, compact = false) {
  if (isExampleJob(job) || !Number.isInteger(job.observed_days) || job.observed_days < 0) return '';
  const notes = [];
  if (!compact || job.observed_days > 45 || (job.days_open != null && job.observed_days > job.days_open + 14)) {
    notes.push(`First seen by Ghostless ${job.observed_days}d ago`);
  }
  if (job.relisted_count > 0) notes.push(`Relisted ${Number(job.relisted_count)}×`);
  if (!compact && Number.isFinite(job.company_median_close_days)) {
    notes.push(`Company median time-to-close ${job.company_median_close_days}d`);
  }
  if (!notes.length) return '';
  const caveat = 'Title and location matches may be separate roles. Time-to-close measures disappearance from a feed, not a hire.';
  if (compact) return `<span class="badge fx-refreshed" title="${caveat}">${notes.join(' · ')}</span>`;
  return `<p class="history-note"><strong>${notes.join(' · ')}</strong><br>${caveat}</p>`;
}

export function freshnessBadge(job, meter = false) {
  if (isExampleJob(job)) return '<span class="tag t-neutral">EXAMPLE · Not a confirmed opening</span>';
  const days = listingAge(job);
  const published = atsTime(job.first_published_at);
  const updated = atsTime(job.updated_at);
  const gap = updateGap(published, updated);
  const tier = job.freshness_tier;
  if (days === null || !hasAtsDate(job) || !['FRESH','ACTIVE','AGING','GHOST'].includes(tier)) {
    return '<span class="badge signal fx-unknown">AGE UNKNOWN</span>';
  }
  if (earlierListing(job)) {
    const seen = atsTime(job.last_seen_at);
    return `<span class="badge signal fx-unknown">${seen === null ? 'EARLIER LISTING' : `Last seen · ${dateLabel(seen)}`}</span>`;
  }
  if (published === null && (updated !== null || job.ats_type === 'workday')) {
    const seen = atsTime(job.last_seen_at);
    const label = updated !== null ? `UPDATE ONLY · ${dateLabel(updated)}`
      : job.age_clamped ? `MINIMUM · ${days}+d`
      : days ? `${tier === 'GHOST' ? 'OLDER' : tier} · ${days}d relative`
      : seen !== null ? `Same-day label · ${dateLabel(seen)}` : 'Relative age only';
    return `<span class="badge signal fx-unknown" title="${esc(freshnessExplanation(job))}">${esc(label)}</span>`;
  }
  const refreshed = tier === 'GHOST' && days <= 45 && gap >= 21;
  const label = refreshed ? 'REFRESHED' : tier === 'GHOST' ? (days > 45 ? 'OPEN' : 'FLAGGED') : tier;
  const cls = refreshed ? 'fx-refreshed' : `fx-${tier.toLowerCase()}`;
  const repost = gap >= 21 || job.repost_count > 0
    ? `<span class="badge fx-refreshed">${gap > 0 ? `Updated +${gap}d after publish` : `${Number(job.repost_count)} update signal(s)`}</span>`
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
      note.textContent = `Indexing live ATS… ${idx.boards_done || 0}/${idx.boards_total || liveRes.companies}`;
    } else {
      dot.classList.remove('warming');
      const liveCount = liveRes.companies_indexed || liveRes.companies;
      note.textContent = liveRes.active_jobs
        ? `Index · ${liveCount} ATS · ${liveRes.active_jobs.toLocaleString()} listings`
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
