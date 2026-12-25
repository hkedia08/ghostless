import "./ats.js";

const KEY = "ghostless_saved_jobs_v1";
export const MAX_JOBS = 100;

function publicText(value, limit) {
  return typeof value === "string" && value.trim().length > 0 && value.length <= limit &&
    !/[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]|https?:\/\/|\?[^\s=&#]+=/i.test(value);
}

export function validDetails({ title, company, location }) {
  return publicText(title, 200) && publicText(company, 120) &&
    (location === undefined || publicText(location, 120));
}

// Always project onto the Tracker contract; local application markers never leave this store.
function publicJob({ title, company, url, location }) {
  return location ? { title, company, url, location } : { title, company, url };
}

export function findSaved(jobs, url) {
  return jobs.find(job => job.url.toLowerCase() === url.toLowerCase());
}

export async function readSaved() {
  const { [KEY]: rows = [] } = await chrome.storage.local.get(KEY);
  if (!Array.isArray(rows) || rows.length > MAX_JOBS) throw new Error("Invalid saved list");
  const seen = new Set();
  return rows.map(row => {
    const listing = globalThis.GhostlessAts.parseAtsUrl(row?.url);
    if (!listing || listing.canonical_url !== row.url || !validDetails(row) ||
        typeof row.applied !== "boolean" || seen.has(row.url.toLowerCase())) {
      throw new Error("Invalid saved job");
    }
    seen.add(row.url.toLowerCase());
    return { ...publicJob(row), applied: row.applied };
  });
}

export function changeSaved(action, job) {
  return navigator.locks.request(KEY, async () => {
    const jobs = await readSaved();
    const existing = findSaved(jobs, job.url);
    let message;
    if (action === "save") {
      if (existing) return { jobs, message: existing.applied ? "Already marked applied here." : "Already saved here." };
      if (jobs.length >= MAX_JOBS) return { jobs, message: "List full. Export and remove a job to make room." };
      const listing = globalThis.GhostlessAts.parseAtsUrl(job.url);
      if (!listing || listing.canonical_url !== job.url || !validDetails(job)) {
        throw new Error("Invalid listing");
      }
      jobs.unshift({ ...publicJob(job), applied: false });
      message = "Job saved in this browser.";
    } else if (!existing) {
      return { jobs, message: "This job is no longer saved." };
    } else if (action === "remove") {
      jobs.splice(jobs.indexOf(existing), 1);
      message = "Removed from this browser.";
    } else if (action === "applied" || action === "undo") {
      existing.applied = action === "applied";
      message = existing.applied ? "Marked applied. Nothing was submitted." : "Applied marker cleared.";
    } else {
      throw new Error("Unknown saved job action");
    }
    await chrome.storage.local.set({ [KEY]: jobs });
    return { jobs, message };
  });
}

export async function exportSaved() {
  const jobs = await readSaved();
  if (!jobs.length) throw new Error("No saved jobs");
  const data = { format: "ghostless-saved-jobs", version: 1, jobs: jobs.map(publicJob) };
  const link = document.createElement("a");
  link.download = "ghostless-saved-jobs.json";
  link.href = URL.createObjectURL(new Blob([JSON.stringify(data)], { type: "application/json" }));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
}
