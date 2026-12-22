export const LS_KEYS = {
  resume: 'ghostless_resume_text',
  tracker: 'ghostless_tracker_v3', // { jobHash: { status, notes, job, updatedAt } }
  searches: 'ghostless_saved_searches_v1',
};

export const {skills: SKILL_LEXICON, aliases: SKILL_ALIASES} = JSON.parse(document.getElementById('skillLexiconData').textContent);

export const STOPWORDS = new Set([
  'the','and','for','with','that','this','from','your','you','are','our','will','have','has','not','but','all','any',
  'can','who','what','how','why','about','into','over','under','more','most','work','working','role','team','company',
  'experience','years','strong','using','build','building','skills','ability','new','senior','staff','lead','principal',
  'distinguished','fellow','junior','entry','mid','level','sr','jr','ii','iii','iv','vi','engineer','engineering',
  'software','developer','specialist','solutions','solution','client','clients','tech','technical','technology',
  'foundations','foundation','core','general','generalist','associate','manager','director','head','vice','president',
  'vp','svp','evp','chief','member','operations','ops','enterprise','business','growth','partner','partners','account',
  'executive','customer','customers','support','success','services','service','systems','system','platform','product',
  'program','project','delivery','enablement','strategy','strategic','commercial','sales','marketing','recruiter',
  'remote','hybrid','onsite','on-site','india','united','states','usa','us','uk','global','europe','emea','apac',
  'amer','americas','regional','office','hq','full','part','time','contract','intern','internship','graduate','campus'
]);

export const publicBase = document.querySelector('meta[name="ghostless-origin"]').content;
export const S = {
  mode: 'live_index',
  view: location.pathname.replace(/\/$/, '') === '/ghost-index' ? 'ghost-index'
    : location.hash === '#tracker' ? 'tracker' : 'jobs',
  q: '',
  loc: '',
  freshness: 'no_ghost',
  company: '',
  groupingOverride: null,
  get one_per_company() { return !this.company && (this.groupingOverride ?? !this.q.trim()); },
  set one_per_company(value) { this.groupingOverride = value; },
  sort: 'freshest',
  page: 1,
  trackerTab: 'SAVED',
  ghostSort: 'ghost_pct',
  ghostMinJobs: 10,
  ghostQ: '',
  compQ: '',
  compHasJobs: true,
  stats: null,
  liveMetrics: null,
  loadedJobs: [],
  companyOptions: [],
  resumeText: '',
  resumeTokens: null,
  resumeSkills: new Set(),
  tracker: {},
  ghostData: null,
  savedSearches: [],
  savedSearchError: '',
  filtersOpen: false,
};

let toastTimer = null;

export const ICON = {
  filter: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3" fill="var(--surface)"/><circle cx="15" cy="17" r="3" fill="var(--surface)"/></svg>`,
  search: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/></svg>`,
  ext: `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M7 17L17 7M7 7h10v10"/></svg>`,
  pin: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>`,
  users: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>`,
  shield: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/></svg>`,
  copy: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
  check: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><polyline points="20 6 9 17 4 12"/></svg>`,
  bookmark: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`,
};

export const esc = v => String(v ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
export function safeUrl(value) {
  if (typeof value !== 'string' || !/^https?:\/\//i.test(value) || /[\s\\<>"\x00-\x1f\x7f]/.test(value)) return '';
  try {
    const url = new URL(value);
    return url.hostname && !url.username && !url.password ? esc(url.href) : '';
  } catch { return ''; }
}

export function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}

export function pingEvent(eventName) {
  fetch('/api/events', {
    credentials: 'omit',
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ event: eventName, surface: eventName === 'apply' ? 'openings' : undefined }),
    keepalive: true,
  }).catch(() => {});
}
