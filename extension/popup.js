/**
 * Ghostless MV3 Toolbar Popup Script
 * Strictly uses document.createElement + textContent (zero innerHTML).
 */

const DIRECT_ATS_HOSTS = new Set([
  "boards.greenhouse.io",
  "job-boards.greenhouse.io",
  "jobs.ashbyhq.com",
  "jobs.lever.co",
  "jobs.smartrecruiters.com",
]);

const activeTabBody = document.getElementById("activeTabBody");
const checkForm = document.getElementById("checkForm");
const urlInput = document.getElementById("urlInput");
const checkBtn = document.getElementById("checkBtn");
const manualResult = document.getElementById("manualResult");
const badgesToggle = document.getElementById("badgesToggle");
const apiBaseSelect = document.getElementById("apiBaseSelect");
const apiBaseDesc = document.getElementById("apiBaseDesc");

let currentApiBase = "https://getghostless.vercel.app";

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
  if (DIRECT_ATS_HOSTS.has(host)) {
    return { kind: "direct_ats", url: rawUrl, host };
  }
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
      clearNode(activeTabBody);
      activeTabBody.appendChild(el("div", "tab-status muted", "Running X-Ray on current ATS listing…"));
      const resp = await chrome.runtime.sendMessage({ type: "CHECK_URL", url: info.url });
      renderVerdict(activeTabBody, resp);
      return;
    }

    if (info.kind === "board") {
      renderBoardBanner(
        info.label,
        "Read-only X-Ray pills appear on visible job cards. Click any pill for the full timeline drawer."
      );
      return;
    }

    if (info.kind === "workday") {
      renderBoardBanner(
        info.label,
        "Reading visible page JSON-LD datePosted + Ghostless company index. Zero Workday API calls."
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
      el("div", "tab-status muted", "Paste any Greenhouse, Ashby, Lever, or SmartRecruiters link below.")
    );
  }
}

async function init() {
  const prefResp = await chrome.runtime.sendMessage({ type: "GET_PREFS" });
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
    const raw = urlInput.value.trim();
    if (!raw) return;
    checkBtn.disabled = true;
    checkBtn.textContent = "…";
    manualResult.hidden = false;
    clearNode(manualResult);
    manualResult.appendChild(el("div", "tab-status muted", "Checking official ATS timestamps…"));

    try {
      const resp = await chrome.runtime.sendMessage({ type: "CHECK_URL", url: raw });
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
