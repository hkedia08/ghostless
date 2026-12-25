export const STAGES = {
  SAVED: 'Saved', APPLIED: 'Applied', INTERVIEWING: 'Interviewing',
  OFFER: 'Offer', ACCEPTED: 'Accepted', REJECTED: 'Rejected',
};

export const isTracked = status => typeof status === 'string' && Object.hasOwn(STAGES, status);

export function recordedApplication(entry) {
  return entry?.status === 'APPLIED' || entry?.applicationEvidence?.applied === true;
}

// Preserve explicit milestones, including a legacy Applied status. Never infer earlier steps from an outcome.
export function stageFields(entry, status) {
  const applied = recordedApplication(entry) || status === 'APPLIED';
  return {
    applicationEvidence: applied ? {
      ...entry?.applicationEvidence, applied: true,
      interviewed: entry?.applicationEvidence?.interviewed === true || status === 'INTERVIEWING',
    } : entry?.applicationEvidence,
    hiddenFrom: status === 'SKIPPED' && isTracked(entry?.status) ? entry.status : undefined,
  };
}

// Chrome exports canonical posting URLs. For matching existing public snapshots only, allow
// attribution parameters, application paths, mixed-case UUIDs and SmartRecruiters title suffixes.
export function posting(url, canonicalOnly = false) {
  if (typeof url !== 'string' || url.length > 2048 || /[\s\\<>"\x00-\x1f\x7f]/.test(url)) return null;
  const path = url.split(/[?#]/, 1)[0].replace(/\/(?:apply|application)\/?$/, '').replace(/\/$/, '');
  const parts = /^https:\/\/([a-z.-]+)\/([A-Za-z0-9][A-Za-z0-9._-]{0,79})\/(.+)$/i.exec(path);
  if (!parts) return null;
  const [, host, slug, tail] = parts;
  let ats, id, canonical;
  switch (host.toLowerCase()) {
    case 'boards.greenhouse.io':
    case 'job-boards.greenhouse.io':
      ats = 'greenhouse';
      id = /^jobs\/(\d{1,30})$/.exec(tail)?.[1];
      canonical = `https://job-boards.greenhouse.io/${slug}/jobs/${id}`;
      break;
    case 'jobs.ashbyhq.com':
    case 'jobs.lever.co':
      ats = host.toLowerCase() === 'jobs.lever.co' ? 'lever' : 'ashby';
      id = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.exec(tail)?.[0].toLowerCase();
      canonical = `https://${host.toLowerCase()}/${slug}/${id}`;
      break;
    case 'jobs.smartrecruiters.com':
      ats = 'smartrecruiters';
      id = /^(\d{1,30})(?:-[A-Za-z0-9-]+)?$/.exec(tail)?.[1];
      canonical = `https://jobs.smartrecruiters.com/${slug}/${id}`;
      break;
    default: return null;
  }
  if (!id || (canonicalOnly && url !== canonical && url !== canonical.replace('://job-boards.', '://boards.'))) return null;
  return {key: `${ats}:${slug.toLowerCase()}:${id}`, ats, url: canonical};
}

export function postingIndex(tracker) {
  const index = new Map();
  for (const [hash, entry] of Object.entries(tracker)) {
    const key = posting(entry.job?.url)?.key;
    if (key && (entry.status !== 'NEW' || !index.has(key))) index.set(key, {hash, entry});
  }
  return index;
}

export function duplicatePosting(tracker, job) {
  const key = posting(job?.url)?.key;
  const other = key && postingIndex(tracker).get(key);
  return other && other.hash !== job.job_hash && other.entry.status !== 'NEW' ? other.entry : null;
}

export function applicationCounts(roles) {
  const applied = new Set(), interviewed = new Set();
  for (const [hash, entry] of roles) {
    if (!recordedApplication(entry)) continue;
    const id = posting(entry.job?.url)?.key || hash;
    applied.add(id);
    if (entry.applicationEvidence?.interviewed === true) interviewed.add(id);
  }
  return {applied: applied.size, interviewed: interviewed.size};
}

export function duplicateRoles(roles) {
  const first = new Map(), duplicates = new Set();
  const normalize = value => String(value || '').trim().replace(/\s+/g, ' ').toLowerCase();
  for (const [hash, {job}] of roles) {
    const company = normalize(job?.company_name), title = normalize(job?.title);
    const keys = [posting(job?.url)?.key, company && title && JSON.stringify([company, title])];
    for (const key of keys.filter(Boolean)) {
      if (first.has(key)) duplicates.add(first.get(key)).add(hash);
      else first.set(key, hash);
    }
  }
  return duplicates;
}
