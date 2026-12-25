const DAY = 86400000;

// ATS timestamps are UTC. Date.parse alone also accepts impossible dates such as February 30.
export function atsTime(value, now = Date.now()) {
  if (typeof value !== 'string' ||
      !/^(?!0000)\d{4}-\d\d-\d\d(?:T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?)?$/.test(value)) return null;
  const day = value.slice(0, 10);
  const midnight = Date.parse(day);
  if (!Number.isFinite(midnight) || new Date(midnight).toISOString().slice(0, 10) !== day) return null;
  const utc = value.length > 10 && !/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value + 'Z' : value;
  const time = Date.parse(utc);
  return Number.isFinite(time) && time <= now ? time : null;
}

// An ATS can supply a calendar date. An observation must be a complete, zoned timestamp.
export function observationTime(value, now = Date.now()) {
  return typeof value === 'string' && /T\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(value)
    ? atsTime(value, now) : null;
}

export function dateLabel(time) {
  return time === null ? 'Unknown' : new Date(time).toISOString().slice(0, 10);
}

export function timestampLabel(time) {
  return time === null ? 'Unknown' : new Date(time).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
}

export function updateGap(published, updated) {
  return published !== null && updated !== null && updated > published
    ? Math.floor((updated - published) / DAY) : null;
}

export function listingDates(job) {
  const now = Date.now();
  const seen = observationTime(job.last_seen_at, now);
  const published = job.date_known === 0 ? null : atsTime(job.first_published_at, seen ?? now);
  const update = job.date_known === 0 ? null : atsTime(job.updated_at, seen ?? now);
  // Some feeds repeat publication in the absence of a separate update.
  const updated = published === null || update > published ? update : null;
  return {published, updated, seen, first: observationTime(job.first_seen_at, seen ?? now)};
}

export function listingTimeline(job, verified) {
  const {published, updated, first, seen} = listingDates(job);
  const gap = updateGap(published, updated);
  const plot = verified && gap !== null && seen !== null && updated < seen && dateLabel(published) !== dateLabel(updated);
  const dates = [['Employer posted', published], ['ATS update', updated], [verified ? 'Last verified' : 'Last recorded', seen, true]];
  function row(label, time, observation = false) {
    const day = dateLabel(time);
    const attributes = observation && time !== null
      ? `datetime="${new Date(time).toISOString()}" title="${timestampLabel(time)}"` : `datetime="${day}"`;
    return `<div><dt>${label}</dt><dd>${time === null ? day : `<time ${attributes}>${day}</time>`}</dd></div>`;
  }
  return `<figure class="listing-timeline${gap >= 21 ? ' refreshed' : ''}">
    <figcaption>Listing history <span>${gap >= 21 ? `Refresh +${gap}d · ` : ''}UTC</span></figcaption>
    ${plot ? `<div class="age-track" aria-hidden="true"><i style="left:${100 * (updated - published) / (seen - published)}%"></i></div>` : ''}
    <dl class="age-dates${plot ? '' : ' date-list'}">${dates.map(date => row(...date)).join('')}</dl>
    <dl class="age-dates date-list first-observation">${row('First observed by Ghostless', first, true)}</dl>
  </figure>`;
}

const receipt = document.getElementById('receiptTimeline');
if (receipt) receipt.innerHTML = listingTimeline({
  first_published_at: receipt.dataset.published, updated_at: receipt.dataset.updated,
  first_seen_at: receipt.dataset.firstSeen, last_seen_at: receipt.dataset.checked
}, true);
