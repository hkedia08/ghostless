/**
 * Ghostless MV3 Toolbar Popup Script
 * Strictly uses document.createElement + textContent (zero innerHTML).
 */

import { MAX_JOBS, changeSaved, exportSaved, findSaved, readSaved, validDetails } from "./saved.js";
import { startReview, stopReview } from "./review.js";

const { parseAtsUrl, target: atsTarget } = globalThis.GhostlessAts;
const byId = id => document.getElementById(id);

const activeTabBody = document.getElementById("activeTabBody");
const checkForm = document.getElementById("checkForm");
const urlInput = document.getElementById("urlInput");
const checkBtn = document.getElementById("checkBtn");
const manualResult = document.getElementById("manualResult");
const badgesToggle = document.getElementById("badgesToggle");
const apiBaseSelect = document.getElementById("apiBaseSelect");
const apiBaseDesc = document.getElementById("apiBaseDesc");

let currentApiBase = "https://getghostless.vercel.app";
let active = null;
let manualJob = null;
let saved = null;
let draftUrl = "";
let returnFocus = null;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function clearNode(node) {
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
}

function notice(message = "", error = false) {
  byId("notice").className = error ? "error-msg" : "";
  byId("notice").textContent = message;
}

function showPanel(id) {
  if (!returnFocus && id) returnFocus = document.activeElement;
  if (id !== "contactPanel") stopReview();
  notice();
  for (const node of document.querySelectorAll("[data-home]")) node.hidden = Boolean(id);
  for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.id !== id;
  byId("backBtn").hidden = !id;
  byId("backBtn").textContent = id === "contactPanel" ? "Cancel" : "Back";
  if (id) {
    byId(id).querySelector("h1").focus();
  } else {
    returnFocus?.focus();
    returnFocus = null;
  }
}

function refreshActions() {
  byId("savedBtn").disabled = byId("saveLink").disabled = !saved;
  byId("savedBtn").textContent = saved ? `Saved jobs (${saved.length})` : "Saved jobs";
  byId("listingActions").hidden = !active;
  if (!active) return;
  const match = saved && findSaved(saved, active.listing.canonical_url);
  byId("saveTab").disabled = !saved;
  byId("saveTab").textContent = match ? "View saved job" : "Save job";
  byId("savedStatus").className = match?.applied ? "warning" : "hint";
  byId("savedStatus").textContent = match?.applied
    ? "You marked this job applied here. Check before applying again."
    : match ? "Already saved here. Applied status is manual." : "";
  byId("contactBtn").hidden = !active.listing.canFill;
  byId("contactBtn").disabled = !saved || Boolean(match?.applied);
  byId("fillHint").textContent = match?.applied
    ? "Contact fill is off for jobs marked applied."
    : active.listing.canFill
      ? "Approve blank contact fields only. Ghostless never submits."
      : "Fill manually. Contact fill is only available on supported Greenhouse forms and Lever apply pages.";
}

function renderSaved() {
  byId("jobCount").textContent = `${saved.length}/${MAX_JOBS}`;
  byId("exportJobs").disabled = !saved.length;
  const list = byId("jobList");
  list.replaceChildren();
  if (!saved.length) list.append(el("li", "hint", "No saved jobs yet. Open a listing or paste a direct ATS link."));
  for (const [index, job] of saved.entries()) {
    const row = el("li", "saved-job");
    const link = el("a", "job-title", job.title);
    link.href = job.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const meta = [job.company, job.location].filter(Boolean).join(" · ");
    row.append(link, el("p", "job-company", meta), el("p", "listing-url", job.url));
    if (job.applied) row.append(el("strong", "warning", "Marked applied"));
    const actions = el("div", "action-row");
    const mark = el("button", "btn-secondary", job.applied ? "Undo applied" : "Mark applied");
    const remove = el("button", "btn-secondary", "Remove");
    for (const button of [mark, remove]) {
      button.type = "button";
      button.setAttribute("aria-label", `${button.textContent}: ${job.title} at ${job.company}`);
    }
    mark.addEventListener("click", () => updateJob(job.applied ? "undo" : "applied", job, index));
    remove.addEventListener("click", () => updateJob("remove", job, index));
    actions.append(mark, remove);
    row.append(actions);
    list.append(row);
  }
}

function openSaved() {
  renderSaved();
  showPanel("savedPanel");
}

async function updateJob(action, job, index) {
  let result;
  try {
    result = await changeSaved(action, job);
  } catch {
    notice("Could not update saved jobs. Check local storage and retry. Existing jobs were not replaced.", true);
    return;
  }
  saved = result.jobs;
  refreshActions();
  openSaved();
  notice(result.message);
  if (index !== undefined && saved.length) {
    const row = byId("jobList").children[Math.min(index, saved.length - 1)];
    row.querySelector(action === "remove" ? "button:last-child" : "button").focus();
  }
}

function prepareSave(listing, job) {
  if (!saved || !listing) return;
  const match = findSaved(saved, listing.canonical_url);
  if (match || saved.length >= MAX_JOBS) {
    openSaved();
    if (match) {
      notice(match.applied ? "Already marked applied here. Check before applying again." : "Already saved here.");
      byId("jobList").children[saved.indexOf(match)].querySelector("a").focus();
    } else {
      notice("List full. Export and remove a job to make room.", true);
    }
    return;
  }
  draftUrl = listing.canonical_url;
  byId("saveUrl").textContent = draftUrl;
  byId("saveForm").reset();
  const receipt = job && atsTarget(job.ats, job.slug, job.job_id);
  if (receipt && receipt.canonical_url.toLowerCase() === draftUrl.toLowerCase()) {
    if (typeof job.title === "string") byId("jobTitle").value = job.title;
    if (typeof job.company === "string") byId("jobCompany").value = job.company;
  }
  showPanel("savePanel");
}

function pastedListing() {
  const listing = parseAtsUrl(urlInput.value.trim());
  if (!listing) {
    notice("Use a direct public HTTPS listing from Greenhouse, Ashby, Lever or SmartRecruiters.", true);
    urlInput.focus();
    return null;
  }
  urlInput.value = listing.canonical_url;
  notice();
  return listing;
}

async function initSaved() {
  byId("backBtn").addEventListener("click", () => showPanel(null));
  byId("savedBtn").addEventListener("click", openSaved);
  byId("saveTab").addEventListener("click", () => prepareSave(active.listing, active.job));
  byId("saveLink").addEventListener("click", () => prepareSave(pastedListing(), manualJob));
  byId("saveForm").addEventListener("submit", event => {
    event.preventDefault();
    const job = { title: byId("jobTitle").value.trim(), company: byId("jobCompany").value.trim(), url: draftUrl };
    const location = byId("jobLocation").value.trim();
    if (location) job.location = location;
    if (!validDetails(job)) {
      notice("Use a public title (up to 200 characters), company and optional location (120 each). Leave out links and tracking details.", true);
      return;
    }
    updateJob("save", job);
  });
  byId("exportJobs").addEventListener("click", async () => {
    try {
      await exportSaved();
      notice("Download requested. Choose the JSON file in Tracker to import.");
    } catch {
      notice("Could not export the local list. Reopen Saved jobs and retry.", true);
    }
  });
  byId("contactBtn").addEventListener("click", event => {
    if (!event.isTrusted || !active?.listing.canFill) return;
    showPanel("contactPanel");
    startReview(active);
  });
  try {
    await chrome.storage.local.setAccessLevel({ accessLevel: "TRUSTED_CONTEXTS" });
    saved = await readSaved();
    refreshActions();
  } catch {
    notice("Saved jobs unavailable. Check local storage. Saving and contact fill are off.", true);
  }
}

function pillClassForJob(job) {
  if (!job) return "pill-neutral";
  if (job.repost_gap_days >= 21) return "pill-reposted";
  if (job.tier === "FRESH") return "pill-fresh";
  if (job.tier === "ACTIVE") return "pill-active";
  if (job.tier === "AGING") return "pill-aging";
  if (job.tier === "GHOST") return "pill-ghost";
  return "pill-neutral";
}

function shortDate(iso) {
  if (typeof iso !== "string" || iso.length < 10) return "Unknown";
  return iso.slice(0, 10);
}

function updateQuickLinks(apiBase) {
  currentApiBase = apiBase;
  const host = apiBase.replace(/^https?:\/\//, "");
  apiBaseDesc.textContent = host;
  const utm = "?utm_source=chrome_ext&utm_medium=popup";
  document.getElementById("linkOpenings").href = `${apiBase}/${utm}`;
  document.getElementById("linkCheck").href = `${apiBase}/check${utm}`;
  document.getElementById("linkInternships").href = `${apiBase}/internships${utm}`;
  document.getElementById("linkReport").href = `${apiBase}/report${utm}`;
}

function renderVerdict(container, response) {
  clearNode(container);
  container.hidden = false;

  if (!response || !response.ok || !response.job) {
    const errBox = el(
      "div",
      "error-msg",
      (response && response.error) || "Unable to verify this URL right now."
    );
    container.appendChild(errBox);

    if (response && response.fallback_receipt_url) {
      const link = el("a", "btn-secondary", "Open Receipt on Ghostless ↗");
      link.href = `${response.fallback_receipt_url}?utm_source=chrome_ext&utm_medium=popup`;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      container.appendChild(link);
    }
    return;
  }

  const job = response.job;
  const box = el("div", "verdict-box");

  const top = el("div", "verdict-top");
  const pill = el("span", `pill ${pillClassForJob(job)}`);
  pill.appendChild(el("span", "pill-dot"));
  pill.appendChild(el("span", "", job.badge_label || job.verdict || "CHECKED"));
  top.appendChild(pill);
  if (job.ats) {
    top.appendChild(el("span", "ats-tag", job.ats));
  }
  box.appendChild(top);

  if (job.title) {
    box.appendChild(el("div", "job-title", job.title));
  }
  if (job.company) {
    const companyText =
      response.company_index && response.company_index.health_grade
        ? `${job.company} · Ghost Index Grade ${response.company_index.health_grade}`
        : job.company;
    box.appendChild(el("div", "job-company", companyText));
  }

  const dates = el("div", "dates-grid");
  const todayIso = new Date().toISOString().slice(0, 10);
  const cols = [
    ["Published", shortDate(job.first_published)],
    ["Updated", shortDate(job.updated_at)],
    ["Today", todayIso],
  ];
  for (const [label, val] of cols) {
    const cell = el("div", "date-cell");
    cell.appendChild(el("span", "date-label", label));
    cell.appendChild(el("span", "date-val", val));
    dates.appendChild(cell);
  }
  box.appendChild(dates);

  const actions = el("div", "action-row");
  const shareBtn = el("button", "btn-secondary", "Copy Receipt");
  shareBtn.type = "button";
  shareBtn.addEventListener("click", async () => {
    const receiptLink = job.receipt_url
      ? `${job.receipt_url}?utm_source=chrome_ext&utm_medium=share_card`
      : `${currentApiBase}/check?utm_source=chrome_ext`;
    const blurb = `${job.badge_label} — ${job.title || "Job"} at ${job.company || "Company"} (First published: ${shortDate(
      job.first_published
    )}). ATS date signal, not proof of fake jobs. ${receiptLink}`;
    try {
      await navigator.clipboard.writeText(blurb);
      shareBtn.textContent = "Copied!";
      setTimeout(() => {
        shareBtn.textContent = "Copy Receipt";
      }, 1800);
    } catch {
      shareBtn.textContent = "Copy failed";
    }
  });
  actions.appendChild(shareBtn);

  const openLink = el("a", "btn-secondary", "View on Ghostless ↗");
  openLink.href = job.receipt_url
    ? `${job.receipt_url}?utm_source=chrome_ext&utm_medium=popup`
    : `${currentApiBase}/check?utm_source=chrome_ext`;
  openLink.target = "_blank";
  openLink.rel = "noopener noreferrer";
  actions.appendChild(openLink);

  box.appendChild(actions);
  container.appendChild(box);
}

function classifyTabUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.startsWith("https://")) {
    return { kind: "other" };
  }
  let u;
  try {
    u = new URL(rawUrl);
  } catch {
    return { kind: "other" };
  }
  const host = u.hostname.toLowerCase();
  const listing = parseAtsUrl(rawUrl);
  if (listing) return { kind: "direct_ats", listing };
  if ((host === "www.linkedin.com" || host === "linkedin.com") && u.pathname.startsWith("/jobs")) {
    return { kind: "board", label: "LinkedIn Jobs" };
  }
  if (host === "www.indeed.com" || host === "indeed.com" || host === "in.indeed.com") {
    return { kind: "board", label: "Indeed" };
  }
  if (host.endsWith(".myworkdayjobs.com")) {
    return { kind: "workday", label: "Workday (Safe Mode)" };
  }
  return { kind: "other", host };
}

function renderBoardBanner(label, detail) {
  clearNode(activeTabBody);
  const banner = el("div", "surface-banner");
  banner.appendChild(el("span", "live-dot"));
  const textCol = el("div");
  textCol.appendChild(el("div", "job-title", `Active on ${label}`));
  textCol.appendChild(el("div", "job-company", detail));
  banner.appendChild(textCol);
  activeTabBody.appendChild(banner);
}

async function inspectActiveTab() {
  active = null;
  refreshActions();
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.url) {
      clearNode(activeTabBody);
      activeTabBody.appendChild(
        el("div", "tab-status muted", "Open a supported job listing or paste an ATS link below.")
      );
      return;
    }

    const info = classifyTabUrl(tab.url);
    if (info.kind === "direct_ats") {
      const current = { tabId: tab.id, windowId: tab.windowId, href: tab.url, listing: info.listing };
      active = current;
      refreshActions();
      clearNode(activeTabBody);
      activeTabBody.appendChild(el("div", "tab-status muted", "Running X-Ray on current ATS listing…"));
      const resp = await chrome.runtime.sendMessage({ type: "CHECK_URL", url: info.listing.canonical_url })
        .catch(() => ({ ok: false, error: "X-Ray unavailable. You can enter listing details yourself." }));
      if (active !== current) return;
      current.job = resp?.ok ? resp.job : null;
      renderVerdict(activeTabBody, resp);
      return;
    }

    if (info.kind === "board") {
      renderBoardBanner(
        info.label,
        "Read-only X-Ray badges. Open the employer’s direct ATS listing to save a job. No contact fill here."
      );
      return;
    }

    if (info.kind === "workday") {
      renderBoardBanner(
        info.label,
        "Read-only page dates and company index. No Workday API calls, saving or contact fill here."
      );
      return;
    }

    clearNode(activeTabBody);
    activeTabBody.appendChild(
      el(
        "div",
        "tab-status muted",
        "Not a supported job board. Paste any Greenhouse, Ashby, Lever, or SmartRecruiters link below."
      )
    );
  } catch {
    clearNode(activeTabBody);
    activeTabBody.appendChild(
      el("div", "tab-status muted", "Could not inspect this tab. Paste a supported listing below.")
    );
  }
}

async function init() {
  initSaved();
  const prefResp = await chrome.runtime.sendMessage({ type: "GET_PREFS" }).catch(() => {
    notice("X-Ray preferences unavailable. You can still save public listings locally.", true);
  });
  if (prefResp && prefResp.ok && prefResp.prefs) {
    badgesToggle.checked = Boolean(prefResp.prefs.badgesEnabled);
    apiBaseSelect.value = prefResp.prefs.apiBase;
    updateQuickLinks(prefResp.prefs.apiBase);
  }

  badgesToggle.addEventListener("change", async () => {
    await chrome.runtime.sendMessage({
      type: "SET_PREFS",
      patch: { badgesEnabled: badgesToggle.checked },
    });
  });

  apiBaseSelect.addEventListener("change", async () => {
    const resp = await chrome.runtime.sendMessage({
      type: "SET_PREFS",
      patch: { apiBase: apiBaseSelect.value },
    });
    if (resp && resp.ok && resp.prefs) {
      updateQuickLinks(resp.prefs.apiBase);
      inspectActiveTab();
    }
  });

  checkForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const listing = pastedListing();
    if (!listing) return;
    manualJob = null;
    checkBtn.disabled = true;
    checkBtn.textContent = "…";
    manualResult.hidden = false;
    clearNode(manualResult);
    manualResult.appendChild(el("div", "tab-status muted", "Checking official ATS timestamps…"));

    try {
      const resp = await chrome.runtime.sendMessage({ type: "CHECK_URL", url: listing.canonical_url });
      manualJob = resp?.ok ? resp.job : null;
      renderVerdict(manualResult, resp);
    } catch {
      renderVerdict(manualResult, { ok: false, error: "Extension service worker unavailable." });
    } finally {
      checkBtn.disabled = false;
      checkBtn.textContent = "X-Ray";
    }
  });

  await inspectActiveTab();
}

init();
