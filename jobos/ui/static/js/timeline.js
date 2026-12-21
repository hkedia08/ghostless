const DAY = 86400000;

// ATS timestamps are UTC. Date.parse alone also accepts impossible dates such as February 30.
export function atsTime(value, now = Date.now()) {
  if (typeof value !== 'string' ||
      !/^\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?)?$/.test(value)) return null;
  const day = value.slice(0, 10);
  const midnight = Date.parse(day);
  if (!Number.isFinite(midnight) || new Date(midnight).toISOString().slice(0, 10) !== day) return null;
  const utc = value.length > 10 && !/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value + 'Z' : value;
  const time = Date.parse(utc);
  return Number.isFinite(time) && time <= now ? time : null;
}

export function dateLabel(time) {
  return time === null ? 'Unknown' : new Date(time).toISOString().slice(0, 10);
}

export function updateGap(published, updated) {
  return published !== null && updated !== null && updated > published
    ? Math.floor((updated - published) / DAY) : null;
}

export function listingTimeline(first, last) {
  const now = Date.now();
  const published = atsTime(first, now);
  const updated = atsTime(last, now);
  const gap = updateGap(published, updated);
  const plot = gap !== null && updated < now && dateLabel(published) !== dateLabel(updated);
  const dates = [['Published', published], ['Updated', updated], ['Today', now]];
  return `<figure class="listing-timeline${gap >= 21 ? ' refreshed' : ''}">
    <figcaption>Listing age <span>${gap >= 21 ? `Refresh +${gap}d` : 'UTC'}</span></figcaption>
    ${plot ? `<div class="age-track" aria-hidden="true"><i style="left:${100 * (updated - published) / (now - published)}%"></i></div>` : ''}
    <dl class="age-dates${plot ? '' : ' date-list'}">${dates.map(([label, time]) =>
      `<div><dt>${label}</dt><dd>${dateLabel(time)}</dd></div>`).join('')}</dl>
  </figure>`;
}

const receipt = document.getElementById('receiptTimeline');
if (receipt) receipt.innerHTML = listingTimeline(receipt.dataset.published, receipt.dataset.updated);
