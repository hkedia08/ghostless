/**
 * Ghostless MV3 Content Script (Isolated World)
 *
 * Security & ToS invariants:
 * - Pure read-only DOM extraction: ZERO fetch()/XHR, ZERO document.cookie access
 * - Strictly ZERO innerHTML / outerHTML / insertAdjacentHTML / eval / new Function
 * - All UI mounted inside Shadow DOM (mode: 'open') with :host { all: initial }
 * - All network lookups delegated via chrome.runtime.sendMessage to sw.js
 */

(() => {
  "use strict";

  if (window.__GHOSTLESS_CONTENT_LOADED__) return;
  window.__GHOSTLESS_CONTENT_LOADED__ = true;

  const DEFAULT_API_BASE = "https://getghostless.vercel.app";
  const DISCLAIMER =
    "ATS timestamp signal, not proof of fake jobs. A refresh can be an edit or requisition update. Confirm availability directly with the employer.";
  const DAY_MS = 86400000;
  const MAX_BATCH_CARDS = 25;
  const FLUSH_DEBOUNCE_MS = 400;
  const MUTATION_DEBOUNCE_MS = 350;

  const DIRECT_ATS_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.ashbyhq.com": "ashby",
    "jobs.lever.co": "lever",
    "jobs.smartrecruiters.com": "smartrecruiters",
  };

  const UUID_RE = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;
  const NUMERIC_RE = /^[0-9]{1,30}$/;
  const SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/;

  let currentPrefs = {
    apiBase: DEFAULT_API_BASE,
    badgesEnabled: true,
    ghostsFlaggedCount: 0,
    milestoneDismissed: false,
  };

  let lastUrl = window.location.href;
  let drawerRoot = null;
  let drawerShadow = null;
  let drawerTriggerEl = null;
  let intersectionObserver = null;
  let mutationObserver = null;
  let mutationTimer = null;
  let flushTimer = null;
  let cardSeq = 0;

  const pendingCards = new Map(); // sig -> { client_id, anchorEl, surface, item }
  const observedElements = new WeakMap(); // element -> { sig, anchorEl, surface, item }

  /* ------------------------------------------------------------------ */
  /* Shadow DOM Stylesheets (Obsidian Dark Ghostless Design System)     */
  /* ------------------------------------------------------------------ */

  const PILL_CSS = `
    :host {
      all: initial;
      display: inline-flex;
      vertical-align: middle;
      margin-left: 8px;
      font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
      font-variant-numeric: tabular-nums;
      line-height: 1;
      box-sizing: border-box;
      --gl-bg: #08090c;
      --gl-surface: #101218;
      --gl-border: rgba(255, 255, 255, 0.14);
      --gl-text: #f3f4f6;
      --gl-muted: #9ca3af;
      --gl-emerald: #10b981;
      --gl-sky: #38bdf8;
      --gl-amber: #f59e0b;
      --gl-red: #ef4444;
      --gl-orange: #fb923c;
    }
    .gl-pill {
      all: unset;
      box-sizing: border-box;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--gl-bg);
      border: 1px solid var(--gl-border);
      color: var(--gl-text);
      font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.02em;
      line-height: 1.15;
      cursor: pointer;
      white-space: nowrap;
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.28);
      transition: transform 120ms ease, border-color 120ms ease, background-color 120ms ease;
    }
    .gl-pill:hover {
      background: var(--gl-surface);
      transform: translateY(-0.5px);
    }
    .gl-pill:focus-visible {
      outline: 2px solid var(--gl-emerald);
      outline-offset: 2px;
    }
    .gl-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      flex: none;
      background: currentColor;
    }
    .gl-tone-fresh {
      color: var(--gl-emerald);
      border-color: rgba(16, 185, 129, 0.42);
      background: linear-gradient(180deg, rgba(16, 185, 129, 0.14), rgba(8, 9, 12, 0.96));
    }
    .gl-tone-active {
      color: var(--gl-sky);
      border-color: rgba(56, 189, 248, 0.38);
      background: linear-gradient(180deg, rgba(56, 189, 248, 0.12), rgba(8, 9, 12, 0.96));
    }
    .gl-tone-aging {
      color: var(--gl-amber);
      border-color: rgba(245, 158, 11, 0.44);
      background: linear-gradient(180deg, rgba(245, 158, 11, 0.14), rgba(8, 9, 12, 0.96));
    }
    .gl-tone-ghost {
      color: var(--gl-red);
      border-color: rgba(239, 68, 68, 0.48);
      background: linear-gradient(180deg, rgba(239, 68, 68, 0.16), rgba(8, 9, 12, 0.96));
    }
    .gl-tone-reposted {
      color: var(--gl-orange);
      border-color: rgba(251, 146, 60, 0.48);
      background: linear-gradient(180deg, rgba(251, 146, 60, 0.16), rgba(8, 9, 12, 0.96));
    }
    .gl-tone-neutral {
      color: #cbd5e1;
      border-color: rgba(255, 255, 255, 0.16);
      background: #0d1016;
    }
    .gl-tone-loading {
      color: var(--gl-muted);
      border-color: rgba(255, 255, 255, 0.12);
      background: #0d1016;
      cursor: default;
    }
    @media (prefers-reduced-motion: reduce) {
      .gl-pill { transition: none; }
    }
  `;

  const DRAWER_CSS = `
    :host {
      all: initial;
      position: fixed;
      inset: 0;
      z-index: 2147483647;
      pointer-events: none;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
      font-variant-numeric: tabular-nums;
      color: #f3f4f6;
      --bg: #08090c;
      --surface: #101218;
      --surface-2: #161a23;
      --well: #0c0e13;
      --border: rgba(255, 255, 255, 0.10);
      --border-strong: rgba(255, 255, 255, 0.18);
      --text: #f3f4f6;
      --text-2: #adb5c2;
      --text-3: #838d9e;
      --emerald: #10b981;
      --sky: #38bdf8;
      --amber: #f59e0b;
      --red: #ef4444;
      --orange: #fb923c;
      --mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
    }
    * { box-sizing: border-box; }
    .backdrop {
      position: fixed;
      inset: 0;
      background: rgba(4, 6, 10, 0.62);
      backdrop-filter: blur(2px);
      opacity: 0;
      pointer-events: none;
      transition: opacity 180ms ease;
    }
    .backdrop.open {
      opacity: 1;
      pointer-events: auto;
    }
    .panel {
      position: fixed;
      top: 0;
      right: 0;
      bottom: 0;
      width: 360px;
      max-width: 100vw;
      background: var(--bg);
      border-left: 1px solid var(--border-strong);
      box-shadow: -20px 0 60px rgba(0, 0, 0, 0.6);
      display: flex;
      flex-direction: column;
      transform: translateX(100%);
      pointer-events: auto;
      transition: transform 200ms cubic-bezier(0.16, 1, 0.3, 1);
    }
    .panel.open {
      transform: translateX(0);
    }
    .drawer-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 16px 18px 14px;
      border-bottom: 1px solid var(--border);
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 9px;
    }
    .brand-title {
      font-size: 14px;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--text);
    }
    .brand-sub {
      font-family: var(--mono);
      font-size: 10px;
      color: var(--emerald);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .close-btn {
      all: unset;
      width: 30px;
      height: 30px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text-2);
      display: grid;
      place-items: center;
      font-size: 16px;
      cursor: pointer;
    }
    .close-btn:hover {
      background: var(--surface-2);
      color: var(--text);
      border-color: var(--border-strong);
    }
    .close-btn:focus-visible {
      outline: 2px solid var(--emerald);
      outline-offset: 2px;
    }
    .drawer-body {
      flex: 1;
      overflow-y: auto;
      padding: 16px 18px 20px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .verdict-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-family: var(--mono);
      font-size: 11.5px;
      font-weight: 700;
      padding: 4px 10px;
      border-radius: 999px;
      border: 1px solid transparent;
    }
    .badge-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: currentColor;
    }
    .badge-fresh { color: var(--emerald); background: rgba(16,185,129,0.14); border-color: rgba(16,185,129,0.38); }
    .badge-active { color: var(--sky); background: rgba(56,189,248,0.13); border-color: rgba(56,189,248,0.36); }
    .badge-aging { color: var(--amber); background: rgba(245,158,11,0.14); border-color: rgba(245,158,11,0.38); }
    .badge-ghost { color: var(--red); background: rgba(239,68,68,0.15); border-color: rgba(239,68,68,0.42); }
    .badge-reposted { color: var(--orange); background: rgba(251,146,60,0.15); border-color: rgba(251,146,60,0.42); }
    .badge-neutral { color: var(--text-2); background: var(--surface-2); border-color: var(--border); }
    .source-chip {
      font-family: var(--mono);
      font-size: 10px;
      color: var(--text-3);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 3px 7px;
      text-transform: uppercase;
    }
    .role-title {
      font-size: 15px;
      font-weight: 650;
      line-height: 1.32;
      color: var(--text);
      margin: 0;
    }
    .role-company {
      font-size: 12.5px;
      color: var(--text-2);
      margin-top: 3px;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 13px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .card-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-family: var(--mono);
      font-size: 10px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-3);
    }
    .gap-chip {
      color: var(--orange);
      background: rgba(251, 146, 60, 0.14);
      border: 1px solid rgba(251, 146, 60, 0.34);
      border-radius: 999px;
      padding: 2px 7px;
      font-size: 10px;
    }
    .track {
      position: relative;
      height: 6px;
      border-radius: 999px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      margin: 4px 0 2px;
    }
    .track-fill {
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      border-radius: 999px;
      background: linear-gradient(90deg, var(--emerald), var(--sky));
    }
    .track-fill.refreshed {
      background: linear-gradient(90deg, var(--amber), var(--orange), var(--red));
    }
    .track-fill.stale {
      background: linear-gradient(90deg, var(--amber), var(--red));
    }
    .track-node {
      position: absolute;
      top: 50%;
      width: 11px;
      height: 11px;
      border-radius: 50%;
      transform: translate(-50%, -50%);
      border: 2px solid var(--bg);
    }
    .node-start { left: 0%; background: var(--emerald); }
    .node-end { left: 100%; background: var(--text); }
    .node-mid { background: var(--sky); box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.22); }
    .node-mid.refreshed { background: var(--orange); box-shadow: 0 0 0 3px rgba(251, 146, 60, 0.28); }
    .timeline-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }
    .tl-col {
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .tl-col.mid { text-align: center; }
    .tl-col.end { text-align: right; }
    .tl-label {
      font-family: var(--mono);
      font-size: 9.5px;
      color: var(--text-3);
      text-transform: uppercase;
    }
    .tl-date {
      font-family: var(--mono);
      font-size: 11.5px;
      font-weight: 700;
      color: var(--text);
    }
    .ghost-index-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }
    .metric-box {
      background: var(--well);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 9px;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .metric-val {
      font-family: var(--mono);
      font-size: 14px;
      font-weight: 700;
      color: var(--text);
    }
    .metric-val.good { color: var(--emerald); }
    .metric-val.warn { color: var(--amber); }
    .metric-val.bad { color: var(--red); }
    .metric-lbl {
      font-size: 10px;
      color: var(--text-3);
    }
    .grade-pill {
      font-family: var(--mono);
      font-size: 11px;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 6px;
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      color: var(--emerald);
    }
    .note-box {
      font-size: 11.5px;
      line-height: 1.48;
      color: var(--text-2);
      background: var(--well);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 9px 11px;
    }
    .actions {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .btn-primary {
      all: unset;
      box-sizing: border-box;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      width: 100%;
      padding: 10px 14px;
      border-radius: 8px;
      background: var(--emerald);
      color: #04130d;
      font-family: var(--mono);
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
      text-align: center;
    }
    .btn-primary:hover { opacity: 0.92; }
    .btn-secondary {
      all: unset;
      box-sizing: border-box;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      width: 100%;
      padding: 9px 12px;
      border-radius: 8px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      text-align: center;
    }
    .btn-secondary:hover {
      background: #1d222e;
      border-color: var(--border-strong);
    }
    .share-subrow {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 6px;
    }
    .btn-mini {
      all: unset;
      box-sizing: border-box;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 7px 6px;
      border-radius: 7px;
      background: var(--well);
      border: 1px solid var(--border);
      color: var(--text-2);
      font-family: var(--mono);
      font-size: 10.5px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      text-align: center;
    }
    .btn-mini:hover {
      color: var(--text);
      border-color: var(--border-strong);
    }
    .milestone {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      background: rgba(16, 185, 129, 0.08);
      border: 1px solid rgba(16, 185, 129, 0.25);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 11px;
      color: #a7f3d0;
    }
    .milestone-close {
      all: unset;
      cursor: pointer;
      color: var(--text-3);
      font-size: 14px;
      padding: 0 4px;
    }
    .disclaimer {
      font-size: 11px;
      line-height: 1.45;
      color: var(--text-3);
      border-top: 1px solid var(--border);
      padding-top: 11px;
    }
    @media (prefers-reduced-motion: reduce) {
      .backdrop, .panel { transition: none; }
    }
  `;

  let pillStyleSheet = null;
  let drawerStyleSheet = null;

  function applyShadowCss(shadow, cssText, cachedSheet, setCache) {
    try {
      let sheet = cachedSheet;
      if (!sheet) {
        sheet = new CSSStyleSheet();
        sheet.replaceSync(cssText);
        setCache(sheet);
      }
      shadow.adoptedStyleSheets = [sheet];
    } catch {
      const styleEl = document.createElement("style");
      styleEl.textContent = cssText;
      shadow.appendChild(styleEl);
    }
  }

  /* ------------------------------------------------------------------ */
  /* DOM Helpers (Strictly createElement + textContent)                 */
  /* ------------------------------------------------------------------ */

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

  function buildGhostLogoSvg(size) {
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 64 64");
    svg.setAttribute("width", String(size));
    svg.setAttribute("height", String(size));
    svg.setAttribute("aria-hidden", "true");

    const bg = document.createElementNS(NS, "rect");
    bg.setAttribute("width", "64");
    bg.setAttribute("height", "64");
    bg.setAttribute("rx", "14");
    bg.setAttribute("fill", "#101218");
    bg.setAttribute("stroke", "rgba(255,255,255,0.14)");
    bg.setAttribute("stroke-width", "2");

    const topCut = document.createElementNS(NS, "path");
    topCut.setAttribute("d", "M11 38.89V26A19 19 0 0 1 44.64 13.89Z");
    topCut.setAttribute("fill", "#f8fafc");

    const bottomCut = document.createElementNS(NS, "path");
    bottomCut.setAttribute(
      "d",
      "M48.12 20.28A19 19 0 0 1 49 26V55L39.5 47.5L30 55L20.5 47.5L11 55V47.86Z"
    );
    bottomCut.setAttribute("fill", "#f8fafc");

    const dot = document.createElementNS(NS, "circle");
    dot.setAttribute("cx", "52.5");
    dot.setAttribute("cy", "13");
    dot.setAttribute("r", "5.8");
    dot.setAttribute("fill", "#10b981");

    svg.append(bg, topCut, bottomCut, dot);
    return svg;
  }

  function safeDateStr(iso) {
    if (typeof iso !== "string" || iso.length < 10) return "Unknown";
    return iso.slice(0, 10);
  }

  function parseUtcMs(iso) {
    if (typeof iso !== "string" || !iso) return null;
    const ms = Date.parse(iso);
    return Number.isFinite(ms) ? ms : null;
  }

  function hashString(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(36);
  }

  /* ------------------------------------------------------------------ */
  /* Verdict Tone & Label Formatting                                    */
  /* ------------------------------------------------------------------ */

  function toneForPayload(payload) {
    const job = payload && payload.job;
    if (job) {
      if (job.repost_gap_days >= 21) return "reposted";
      if (job.tier === "FRESH") return "fresh";
      if (job.tier === "ACTIVE") return "active";
      if (job.tier === "AGING") return "aging";
      if (job.tier === "GHOST") return "ghost";
      return "neutral";
    }
    if (payload && payload.company_index) return "neutral";
    return "neutral";
  }

  function pillLabelForPayload(payload) {
    const job = payload && payload.job;
    if (job) {
      if (job.badge_label) return ["high", "medium"].includes(payload.confidence)
        ? `Possible match · ${job.badge_label}` : job.badge_label;
      if (job.repost_gap_days >= 21) return `REFRESHED · +${job.repost_gap_days}d`;
      if (typeof job.days_open === "number") {
        if (job.days_open > 45) return `OPEN >45d · ${job.days_open}d`;
        if (job.days_open >= 22) return `AGING · ${job.days_open}d`;
        if (job.days_open >= 4) return `ACTIVE · ${job.days_open}d`;
        return `FRESH · ${job.days_open}d`;
      }
      return "AGE UNKNOWN";
    }
    const ci = payload && payload.company_index;
    if (ci) {
      const med = ci.median_days_open != null ? ` · ${Math.round(ci.median_days_open)}d med` : "";
      return `${ci.name} · Grade ${ci.health_grade || "?"}${med}`;
    }
    return "X-Ray Unavailable";
  }

  /* ------------------------------------------------------------------ */
  /* Shadow DOM Pill Mounting                                           */
  /* ------------------------------------------------------------------ */

  function mountBadge(anchorEl, payload, existingHost) {
    if (!currentPrefs.badgesEnabled || !anchorEl || !anchorEl.isConnected) return null;

    let host = existingHost;
    if (!host || !host.isConnected) {
      host = document.createElement("span");
      host.setAttribute("data-ghostless-badge", "1");
      anchorEl.insertAdjacentElement("afterend", host);
    }

    let shadow = host.shadowRoot;
    if (!shadow) {
      shadow = host.attachShadow({ mode: "open" });
      applyShadowCss(shadow, PILL_CSS, pillStyleSheet, (s) => {
        pillStyleSheet = s;
      });
    } else {
      // Clear previous button while keeping stylesheet
      Array.from(shadow.children).forEach((child) => {
        if (child.tagName !== "STYLE") shadow.removeChild(child);
      });
    }

    const tone = payload.loading ? "loading" : toneForPayload(payload);
    const labelText = payload.loading ? "X-Ray…" : pillLabelForPayload(payload);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `gl-pill gl-tone-${tone}`;
    btn.setAttribute(
      "aria-label",
      payload.loading
        ? "Ghostless checking job listing age"
        : `Ghostless X-Ray: ${labelText}. Click for timeline details.`
    );

    const dot = document.createElement("span");
    dot.className = "gl-dot";
    const text = document.createElement("span");
    text.textContent = labelText;
    btn.append(dot, text);

    if (!payload.loading) {
      btn.addEventListener("click", (evt) => {
        evt.preventDefault();
        evt.stopPropagation();
        openDrawer(payload, btn);
      });
    }

    shadow.appendChild(btn);
    return host;
  }

  function removeAllBadges() {
    document.querySelectorAll("[data-ghostless-badge='1']").forEach((node) => node.remove());
    document.querySelectorAll("[data-ghostless-sig]").forEach((node) => {
      node.removeAttribute("data-ghostless-sig");
    });
    closeDrawer();
  }

  /* ------------------------------------------------------------------ */
  /* Shadow DOM Slide-Out X-Ray Timeline Drawer (360px)                 */
  /* ------------------------------------------------------------------ */

  function ensureDrawerRoot() {
    if (drawerRoot && drawerRoot.isConnected && drawerShadow) return;
    drawerRoot = document.createElement("div");
    drawerRoot.id = "ghostless-xray-drawer-root";
    drawerShadow = drawerRoot.attachShadow({ mode: "open" });
    applyShadowCss(drawerShadow, DRAWER_CSS, drawerStyleSheet, (s) => {
      drawerStyleSheet = s;
    });

    const backdrop = el("div", "backdrop");
    backdrop.addEventListener("click", closeDrawer);

    const panel = el("aside", "panel");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", "Ghostless Job Listing X-Ray Timeline");

    drawerShadow.append(backdrop, panel);
    document.documentElement.appendChild(drawerRoot);

    window.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && drawerShadow) {
        const p = drawerShadow.querySelector(".panel");
        if (p && p.classList.contains("open")) {
          closeDrawer();
        }
      }
    });
  }

  function closeDrawer() {
    if (!drawerShadow) return;
    const backdrop = drawerShadow.querySelector(".backdrop");
    const panel = drawerShadow.querySelector(".panel");
    if (backdrop) backdrop.classList.remove("open");
    if (panel) panel.classList.remove("open");
    if (drawerTriggerEl && typeof drawerTriggerEl.focus === "function") {
      try {
        drawerTriggerEl.focus();
      } catch {
        // Ignore
      }
      drawerTriggerEl = null;
    }
  }

  function openDrawer(payload, triggerEl) {
    ensureDrawerRoot();
    drawerTriggerEl = triggerEl || null;

    const apiBase = payload.apiBase || currentPrefs.apiBase || DEFAULT_API_BASE;
    const job = payload.job || null;
    const companyIndex = payload.company_index || null;
    const tone = toneForPayload(payload);
    const labelText = pillLabelForPayload(payload);

    // Increment local-only milestone counter on aged/reposted inspections
    if (job && (job.tier === "GHOST" || job.repost_gap_days >= 21 || (job.days_open && job.days_open > 45))) {
      chrome.runtime
        .sendMessage({ type: "INCREMENT_FLAGGED" })
        .then((res) => {
          if (res && res.ok) currentPrefs.ghostsFlaggedCount = res.ghostsFlaggedCount;
        })
        .catch(() => {});
    }

    const panel = drawerShadow.querySelector(".panel");
    clearNode(panel);

    // Header
    const header = el("div", "drawer-header");
    const brand = el("div", "brand");
    brand.appendChild(buildGhostLogoSvg(28));
    const brandText = el("div");
    brandText.appendChild(el("div", "brand-title", "Ghostless X-Ray"));
    brandText.appendChild(el("div", "brand-sub", "ATS Listing Timeline"));
    brand.appendChild(brandText);

    const closeBtn = el("button", "close-btn", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "Close Ghostless X-Ray drawer");
    closeBtn.addEventListener("click", closeDrawer);

    header.append(brand, closeBtn);
    panel.appendChild(header);

    // Body
    const body = el("div", "drawer-body");

    // Verdict + Source chip
    const verdictRow = el("div", "verdict-row");
    const badge = el("span", `badge badge-${tone}`);
    badge.appendChild(el("span", "badge-dot"));
    badge.appendChild(el("span", "", labelText));
    verdictRow.appendChild(badge);

    const sourceLabel = payload.workdaySafeMode
      ? "Workday Page JSON-LD"
      : job && job.ats
      ? `${job.ats.toUpperCase()} ATS`
      : companyIndex
      ? "Ghost Index"
      : "Unindexed";
    verdictRow.appendChild(el("span", "source-chip", sourceLabel));
    body.appendChild(verdictRow);

    // Role Title & Company
    const titleBlock = el("div");
    const displayTitle = (job && job.title) || payload.fallbackTitle || "Job Listing";
    const displayCompany =
      (job && job.company) || (companyIndex && companyIndex.name) || payload.fallbackCompany || "";
    titleBlock.appendChild(el("h2", "role-title", displayTitle));
    if (displayCompany) {
      titleBlock.appendChild(el("div", "role-company", displayCompany));
    }
    body.appendChild(titleBlock);

    // Timeline Card (First Published -> Last Updated -> Today)
    if (job) {
      const tlCard = el("div", "card");
      const tlHead = el("div", "card-head");
      tlHead.appendChild(el("span", "", "First Published → Last Updated → Today"));
      if (job.repost_gap_days >= 21) {
        tlHead.appendChild(el("span", "gap-chip", `Refresh +${job.repost_gap_days}d`));
      } else if (typeof job.days_open === "number") {
        tlHead.appendChild(el("span", "", `${job.days_open}${job.age_clamped ? "+" : ""}d age signal`));
      }
      tlCard.appendChild(tlHead);

      const nowMs = Date.now();
      const pubMs = parseUtcMs(job.first_published);
      const updMs = parseUtcMs(job.updated_at);
      const track = el("div", "track");
      const fill = el(
        "div",
        `track-fill${
          job.repost_gap_days >= 21 ? " refreshed" : job.days_open > 45 ? " stale" : ""
        }`
      );
      fill.style.width = "100%";
      track.appendChild(fill);
      track.appendChild(el("span", "track-node node-start"));

      if (pubMs !== null && updMs !== null && nowMs > pubMs && updMs > pubMs && updMs < nowMs) {
        const pct = Math.min(92, Math.max(8, ((updMs - pubMs) / (nowMs - pubMs)) * 100));
        const mid = el("span", `track-node node-mid${job.repost_gap_days >= 21 ? " refreshed" : ""}`);
        mid.style.left = `${pct.toFixed(1)}%`;
        track.appendChild(mid);
      }
      track.appendChild(el("span", "track-node node-end"));
      tlCard.appendChild(track);

      const grid = el("div", "timeline-grid");
      const cols = [
        ["First Published", safeDateStr(job.first_published), ""],
        ["Last Updated", safeDateStr(job.updated_at), "mid"],
        ["Today", new Date(nowMs).toISOString().slice(0, 10), "end"],
      ];
      for (const [lbl, dt, cls] of cols) {
        const col = el("div", `tl-col ${cls}`);
        col.appendChild(el("span", "tl-label", lbl));
        col.appendChild(el("span", "tl-date", dt));
        grid.appendChild(col);
      }
      tlCard.appendChild(grid);
      body.appendChild(tlCard);
    }

    // Workday Safe Mode Provenance Note
    if (payload.workdaySafeMode) {
      const wdNote = el(
        "div",
        "note-box",
        payload.workdayNote ||
          "Workday Safe Mode: parsed locally from this page's structured JSON-LD (datePosted). Workday does not expose ATS edit/repost timestamps."
      );
      body.appendChild(wdNote);
    }

    // Company Ghost Index Scorecard
    if (companyIndex) {
      const ciCard = el("div", "card");
      const ciHead = el("div", "card-head");
      ciHead.appendChild(el("span", "", `${companyIndex.name} · Ghost Index${companyIndex.truncated ? " (partial feed)" : ""}`));
      ciHead.appendChild(el("span", "grade-pill", `Grade ${companyIndex.health_grade || "—"}`));
      ciCard.appendChild(ciHead);

      const metrics = el("div", "ghost-index-grid");

      const freshBox = el("div", "metric-box");
      freshBox.appendChild(
        el(
          "span",
          `metric-val${(companyIndex.fresh_pct || 0) >= 15 ? " good" : ""}`,
          companyIndex.fresh_pct != null ? `${companyIndex.fresh_pct}%` : "—"
        )
      );
      freshBox.appendChild(el("span", "metric-lbl", "Fresh ≤7d"));

      const staleBox = el("div", "metric-box");
      const staleVal = companyIndex.stale_over45_pct;
      staleBox.appendChild(
        el(
          "span",
          `metric-val${staleVal != null ? (staleVal > 35 ? " bad" : staleVal > 20 ? " warn" : " good") : ""}`,
          staleVal != null ? `${staleVal}%` : "—"
        )
      );
      staleBox.appendChild(el("span", "metric-lbl", "Open >45d"));

      const medBox = el("div", "metric-box");
      medBox.appendChild(
        el(
          "span",
          "metric-val",
          companyIndex.median_days_open != null ? `${Math.round(companyIndex.median_days_open)}d` : "—"
        )
      );
      medBox.appendChild(
        el(
          "span",
          "metric-lbl",
          companyIndex.total_open != null ? `Med (${companyIndex.total_open} open)` : "Median age"
        )
      );

      metrics.append(freshBox, staleBox, medBox);
      ciCard.appendChild(metrics);
      body.appendChild(ciCard);
    }

    // Unmatched helper note
    if (!job && !companyIndex) {
      body.appendChild(
        el(
          "div",
          "note-box",
          "This listing is not yet in the Ghostless public index. Click Apply on the job board — if it opens Greenhouse, Ashby, Lever, or SmartRecruiters, Ghostless will run a live X-Ray automatically."
        )
      );
    }

    // Actions: Share Receipt Card + View on Ghostless
    const actions = el("div", "actions");

    const receiptUrl =
      (job && job.receipt_url) ||
      payload.fallbackReceiptUrl ||
      (companyIndex && companyIndex.profile_url) ||
      `${apiBase}/check`;
    const receiptWithUtm = `${receiptUrl}${receiptUrl.includes("?") ? "&" : "?"}utm_source=chrome_ext&utm_medium=drawer`;
    const shareWithUtm = `${receiptUrl}${receiptUrl.includes("?") ? "&" : "?"}utm_source=chrome_ext&utm_medium=share_card`;

    const shareBtn = el("button", "btn-primary", "Share Receipt Card");
    shareBtn.type = "button";
    const shareSubRow = el("div", "share-subrow");
    shareSubRow.hidden = true;

    const shareBlurb = `${labelText} — ${displayTitle}${displayCompany ? ` at ${displayCompany}` : ""}${
      job && job.first_published ? ` (First published ${safeDateStr(job.first_published)})` : ""
    }. ATS timestamp signal, not proof of fake jobs. ${shareWithUtm}`;

    shareBtn.addEventListener("click", async () => {
      shareSubRow.hidden = false;
      try {
        await navigator.clipboard.writeText(shareBlurb);
        shareBtn.textContent = "Receipt Copied to Clipboard ✓";
        setTimeout(() => {
          shareBtn.textContent = "Share Receipt Card";
        }, 2000);
      } catch {
        shareBtn.textContent = "Select a Share Option Below";
      }
    });
    actions.appendChild(shareBtn);

    // Sub-actions for viral receipt sharing
    const pngLink = el("a", "btn-mini", "PNG Card");
    pngLink.href = (job && job.card_png_url) || `${apiBase}/check?utm_source=chrome_ext`;
    pngLink.target = "_blank";
    pngLink.rel = "noopener noreferrer";

    const xLink = el("a", "btn-mini", "Share on X");
    xLink.href = `https://x.com/intent/tweet?text=${encodeURIComponent(shareBlurb)}`;
    xLink.target = "_blank";
    xLink.rel = "noopener noreferrer";

    const mdBtn = el("button", "btn-mini", "Copy MD");
    mdBtn.type = "button";
    mdBtn.addEventListener("click", async () => {
      const md = `**${labelText}** · ${displayTitle}${displayCompany ? ` (${displayCompany})` : ""} — [Ghostless Receipt](${shareWithUtm}) *(ATS timestamp signal, not proof of fake jobs)*`;
      try {
        await navigator.clipboard.writeText(md);
        mdBtn.textContent = "Copied!";
        setTimeout(() => {
          mdBtn.textContent = "Copy MD";
        }, 1600);
      } catch {
        mdBtn.textContent = "Failed";
      }
    });

    if (job?.card_png_url) shareSubRow.appendChild(pngLink);
    shareSubRow.append(xLink, mdBtn);
    actions.appendChild(shareSubRow);

    const viewLink = el("a", "btn-secondary", "View on Ghostless ↗");
    viewLink.href = receiptWithUtm;
    viewLink.target = "_blank";
    viewLink.rel = "noopener noreferrer";
    actions.appendChild(viewLink);

    if (companyIndex && companyIndex.name) {
      const freshWatch = el("a", "btn-secondary", `Watch Fresh ≤72h Roles at ${companyIndex.name} ↗`);
      freshWatch.href = `${apiBase}/?company=${encodeURIComponent(
        companyIndex.name
      )}&freshness=fresh_72h&utm_source=chrome_ext&utm_medium=drawer`;
      freshWatch.target = "_blank";
      freshWatch.rel = "noopener noreferrer";
      actions.appendChild(freshWatch);
    }

    body.appendChild(actions);

    // Non-intrusive local milestone line after >= 5 aged/reposted roles inspected
    if (currentPrefs.ghostsFlaggedCount >= 5 && !currentPrefs.milestoneDismissed) {
      const mile = el("div", "milestone");
      mile.appendChild(
        el(
          "span",
          "",
          `Ghostless just X-rayed ${currentPrefs.ghostsFlaggedCount} aging/reposted roles for you.`
        )
      );
      const dismissBtn = el("button", "milestone-close", "×");
      dismissBtn.type = "button";
      dismissBtn.setAttribute("aria-label", "Dismiss milestone notice");
      dismissBtn.addEventListener("click", () => {
        mile.remove();
        currentPrefs.milestoneDismissed = true;
        chrome.runtime
          .sendMessage({ type: "SET_PREFS", patch: { milestoneDismissed: true } })
          .catch(() => {});
      });
      mile.appendChild(dismissBtn);
      body.appendChild(mile);
    }

    // Honest heuristic disclaimer
    body.appendChild(el("p", "disclaimer", DISCLAIMER));
    panel.appendChild(body);

    const backdrop = drawerShadow.querySelector(".backdrop");
    requestAnimationFrame(() => {
      if (backdrop) backdrop.classList.add("open");
      panel.classList.add("open");
      closeBtn.focus();
    });
  }

  /* ------------------------------------------------------------------ */
  /* Direct ATS Adapter (Greenhouse, Ashby, Lever, SmartRecruiters)     */
  /* ------------------------------------------------------------------ */

  function parseDirectAtsHref(rawUrl) {
    let u;
    try {
      u = new URL(rawUrl);
    } catch {
      return null;
    }
    if (u.protocol !== "https:" || u.port || u.username || u.password) return null;
    const host = u.hostname.toLowerCase();
    const ats = DIRECT_ATS_HOSTS[host];
    if (!ats) return null;
    const segs = u.pathname.replace(/\/+$/, "").split("/").filter(Boolean);

    if (ats === "greenhouse" && segs.length >= 3 && segs[1] === "jobs") {
      if (SLUG_RE.test(segs[0]) && NUMERIC_RE.test(segs[2])) {
        return { ats, slug: segs[0], job_id: segs[2] };
      }
    }
    if ((ats === "ashby" || ats === "lever") && segs.length >= 2) {
      if (SLUG_RE.test(segs[0]) && UUID_RE.test(segs[1])) {
        return { ats, slug: segs[0], job_id: segs[1].toLowerCase() };
      }
    }
    if (ats === "smartrecruiters" && segs.length >= 2) {
      const rawId = segs[1];
      const jobId = /^[0-9]+-[A-Za-z0-9-]+$/.test(rawId) ? rawId.split("-")[0] : rawId;
      if (SLUG_RE.test(segs[0]) && NUMERIC_RE.test(jobId)) {
        return { ats, slug: segs[0], job_id: jobId };
      }
    }
    return null;
  }

  function findPrimaryHeading() {
    const selectors = [
      "h1.app-title",
      "h1.posting-headline",
      ".posting-headline h2",
      "h1.job-title",
      "h1[class*='title']",
      "main h1",
      "h1",
    ];
    for (const sel of selectors) {
      const found = document.querySelector(sel);
      if (found && found.textContent && found.textContent.trim().length > 1) {
        return found;
      }
    }
    return null;
  }

  async function runDirectAtsPage() {
    if (!currentPrefs.badgesEnabled) return;
    const parsed = parseDirectAtsHref(window.location.href);
    if (!parsed) return;

    const heading = findPrimaryHeading();
    if (!heading) return;

    const sig = `ats:${parsed.ats}:${parsed.slug}:${parsed.job_id}`;
    if (heading.getAttribute("data-ghostless-sig") === sig) return;
    heading.setAttribute("data-ghostless-sig", sig);

    const previous = heading.nextElementSibling;
    const loadingHost = mountBadge(heading, { loading: true }, previous?.hasAttribute("data-ghostless-badge") ? previous : null);

    try {
      const resp = await chrome.runtime.sendMessage({
        type: "CHECK_URL",
        ats: parsed.ats,
        slug: parsed.slug,
        job_id: parsed.job_id,
      });

      if (heading.getAttribute("data-ghostless-sig") !== sig) return;
      if (!currentPrefs.badgesEnabled || !heading.isConnected) {
        if (loadingHost) loadingHost.remove();
        return;
      }

      if (resp && resp.ok && resp.job) {
        mountBadge(
          heading,
          {
            apiBase: resp.apiBase,
            job: resp.job,
            company_index: resp.company_index || null,
            fallbackTitle: heading.textContent.trim(),
          },
          loadingHost
        );
      } else {
        mountBadge(
          heading,
          {
            apiBase: (resp && resp.apiBase) || currentPrefs.apiBase,
            job: {
              ats: parsed.ats,
              slug: parsed.slug,
              job_id: parsed.job_id,
              company: parsed.slug,
              title: heading.textContent.trim(),
              tier: "UNKNOWN",
              badge_label: "X-RAY RECEIPT ↗",
              receipt_url: resp && resp.fallback_receipt_url,
            },
            fallbackReceiptUrl: resp && resp.fallback_receipt_url,
            fallbackTitle: heading.textContent.trim(),
          },
          loadingHost
        );
      }
    } catch {
      if (loadingHost) loadingHost.remove();
    }
  }

  /* ------------------------------------------------------------------ */
  /* Workday Safe Mode Adapter (*.myworkdayjobs.com)                    */
  /* Parses client-side <script type="application/ld+json"> + DOM only  */
  /* ------------------------------------------------------------------ */

  function extractWorkdayJsonLd() {
    const scripts = document.querySelectorAll('script[type="application/ld+json"]');
    for (const script of scripts) {
      const raw = script.textContent;
      if (!raw || raw.length > 200000) continue;
      try {
        const parsed = JSON.parse(raw);
        const candidates = [];
        const walk = (node) => {
          if (!node || typeof node !== "object") return;
          if (Array.isArray(node)) {
            node.forEach(walk);
            return;
          }
          const t = node["@type"];
          if (t === "JobPosting" || (Array.isArray(t) && t.includes("JobPosting"))) {
            candidates.push(node);
          }
          if (Array.isArray(node["@graph"])) {
            node["@graph"].forEach(walk);
          }
        };
        walk(parsed);
        if (candidates.length > 0) {
          const jp = candidates[0];
          const org =
            jp.hiringOrganization && typeof jp.hiringOrganization === "object"
              ? jp.hiringOrganization.name
              : "";
          return {
            title: typeof jp.title === "string" ? jp.title.trim() : "",
            company: typeof org === "string" ? org.trim() : "",
            datePosted: typeof jp.datePosted === "string" ? jp.datePosted.trim() : "",
            validThrough: typeof jp.validThrough === "string" ? jp.validThrough.trim() : "",
          };
        }
      } catch {
        // Ignore malformed JSON-LD blocks
      }
    }
    return null;
  }

  function parseWorkdayPostedText() {
    const node = document.querySelector('[data-automation-id="postedOn"]');
    const text = node ? node.textContent.trim() : "";
    if (!text) return null;
    if (/posted\s+today/i.test(text)) return { days: 0, exact: true, text };
    if (/posted\s+yesterday/i.test(text)) return { days: 1, exact: true, text };
    const over30 = text.match(/posted\s+30\+\s+days?\s+ago/i);
    if (over30) return { days: 30, exact: false, over30: true, text };
    const m = text.match(/posted\s+(\d+)\s+days?\s+ago/i);
    if (m) return { days: parseInt(m[1], 10), exact: true, text };
    return null;
  }

  function buildWorkdayLocalJob(ld, domPosted, fallbackCompany, fallbackTitle) {
    let firstPublished = "";
    let daysOpen = null;
    let workdayNote = "Workday did not provide a usable listing date on this page.";

    if (ld && ld.datePosted) {
      const ms = parseUtcMs(ld.datePosted);
      if (ms !== null && ms <= Date.now()) {
        firstPublished = new Date(ms).toISOString();
        daysOpen = Math.max(0, Math.floor((Date.now() - ms) / DAY_MS));
        workdayNote = "Using the structured datePosted from this page. No edit history is available.";
      }
    }
    if (!firstPublished && domPosted) {
      daysOpen = domPosted.days;
      workdayNote = domPosted.over30
        ? `Workday Safe Mode: page displays "${domPosted.text}". Workday caps relative dates at 30+ days and does not expose ATS edit history.`
        : `Workday Safe Mode: inferred from visible page label "${domPosted.text}". Workday does not expose ATS edit history.`;
    }

    let tier = "UNKNOWN";
    let badgeLabel = "AGE UNKNOWN";
    if (domPosted?.over30 && !firstPublished) {
      tier = "AGING";
      badgeLabel = "AGING · 30+d";
    } else if (daysOpen !== null) {
      if (daysOpen > 45) {
        tier = "GHOST";
        badgeLabel = `OPEN >45d · ${daysOpen}d`;
      } else if (daysOpen >= 22) {
        tier = "AGING";
        badgeLabel = `AGING · ${daysOpen}d`;
      } else if (daysOpen >= 4) {
        tier = "ACTIVE";
        badgeLabel = `ACTIVE · ${daysOpen}d`;
      } else {
        tier = "FRESH";
        badgeLabel = `FRESH · ${daysOpen}d`;
      }
    }

    return {
      job: {
        ats: "workday",
        slug: window.location.hostname.split(".")[0] || "workday",
        job_id: "",
        company: (ld && ld.company) || fallbackCompany,
        title: (ld && ld.title) || fallbackTitle,
        first_published: firstPublished,
        updated_at: "",
        age_clamped: Boolean(domPosted?.over30 && !firstPublished),
        days_open: daysOpen,
        repost_gap_days: 0,
        repost_count: 0,
        tier,
        badge_label: badgeLabel,
        verdict: badgeLabel,
        receipt_url: "",
        card_png_url: "",
      },
      workdayNote,
    };
  }

  async function runWorkdaySafeMode() {
    if (!currentPrefs.badgesEnabled || !window.location.pathname.includes("/job/")) return;
    const heading =
      document.querySelector('[data-automation-id="jobPostingHeader"]') ||
      findPrimaryHeading();
    if (!heading) return;

    const ld = extractWorkdayJsonLd();
    const domPosted = parseWorkdayPostedText();
    const tenantSubdomain = window.location.hostname.split(".")[0] || "";
    const title = (ld && ld.title) || heading.textContent.trim();
    const company = (ld && ld.company) || tenantSubdomain;

    const sig = `wd:${hashString(`${window.location.pathname}|${title}|${ld ? ld.datePosted : ""}|${domPosted?.text || ""}`)}`;
    if (heading.getAttribute("data-ghostless-sig") === sig) return;
    heading.setAttribute("data-ghostless-sig", sig);

    const local = buildWorkdayLocalJob(ld, domPosted, company, title);
    const basePayload = {
      apiBase: currentPrefs.apiBase,
      job: local.job,
      company_index: null,
      workdaySafeMode: true,
      workdayNote: local.workdayNote,
      fallbackCompany: company,
      fallbackTitle: title,
    };

    // Mount immediately from local JSON-LD / DOM (0ms network wait)
    const previous = heading.nextElementSibling;
    const host = mountBadge(heading, basePayload, previous?.hasAttribute("data-ghostless-badge") ? previous : null);

    // Enrich with Ghostless Company Ghost Index asynchronously
    if (company) {
      try {
        const resp = await chrome.runtime.sendMessage({
          type: "BATCH_LOOKUP",
          surface: "workday",
          items: [{ client_id: "wd_0", company, title }],
        });
        if (resp && resp.ok && Array.isArray(resp.results) && resp.results[0]) {
          const hit = resp.results[0];
          if (hit.company_index && host && host.isConnected && heading.getAttribute("data-ghostless-sig") === sig) {
            mountBadge(
              heading,
              {
                ...basePayload,
                apiBase: resp.apiBase || currentPrefs.apiBase,
                company_index: hit.company_index,
              },
              host
            );
          }
        }
      } catch {
        // Keep local Workday safe-mode pill intact
      }
    }
  }

  /* ------------------------------------------------------------------ */
  /* Aggregator Adapters (LinkedIn Jobs & Indeed — Read-Only DOM)       */
  /* ------------------------------------------------------------------ */

  function extractAtsHrefInside(rootEl) {
    if (!rootEl) return "";
    const links = rootEl.querySelectorAll("a[href^='https://']");
    for (const a of links) {
      const href = a.getAttribute("href") || "";
      if (parseDirectAtsHref(href)) return href.split(/[?#]/)[0];
    }
    return "";
  }

  function extractLinkedInCards() {
    const extracted = [];

    // 1. Search list rail cards
    const cardNodes = document.querySelectorAll(
      "[data-occludable-job-id], [data-job-id], li.jobs-search-results__list-item, .job-card-container"
    );
    const seenContainers = new Set();

    for (const card of cardNodes) {
      if (seenContainers.has(card)) continue;
      seenContainers.add(card);

      const titleAnchor =
        card.querySelector('a[href*="/jobs/view/"]') ||
        card.querySelector(".job-card-list__title, .job-card-container__link");
      if (!titleAnchor) continue;

      const titleText = (
        titleAnchor.getAttribute("aria-label") ||
        (titleAnchor.querySelector("strong") && titleAnchor.querySelector("strong").textContent) ||
        titleAnchor.textContent ||
        ""
      )
        .replace(/\s+/g, " ")
        .trim()
        .slice(0, 200);

      const companyEl =
        card.querySelector(
          ".artdeco-entity-lockup__subtitle, .job-card-container__primary-description, .job-card-container__company-name"
        ) || null;
      const companyText = companyEl
        ? companyEl.textContent.replace(/\s+/g, " ").trim().split("·")[0].trim().slice(0, 120)
        : "";

      const locEl = card.querySelector(".artdeco-entity-lockup__caption, .job-card-container__metadata-wrapper");
      const locText = locEl ? locEl.textContent.replace(/\s+/g, " ").trim().slice(0, 120) : "";

      if (titleText && companyText) {
        extracted.push({
          observeEl: card,
          anchorEl: titleAnchor,
          surface: "list_card",
          item: { company: companyText, title: titleText, location: locText },
        });
      }
    }

    // 2. Right detail pane / standalone job view
    const detailHeading =
      document.querySelector(".job-details-jobs-unified-top-card__job-title h1") ||
      document.querySelector(".jobs-unified-top-card__job-title") ||
      document.querySelector("main h1");

    if (detailHeading && detailHeading.textContent.trim()) {
      const detailContainer = detailHeading.closest("main, .jobs-search__job-details, .job-view-layout") || document;
      const companyLink = detailContainer.querySelector(
        'a[href*="/company/"], .job-details-jobs-unified-top-card__company-name a, .jobs-unified-top-card__company-name'
      );
      const companyText = companyLink ? companyLink.textContent.replace(/\s+/g, " ").trim().slice(0, 120) : "";
      const titleText = detailHeading.textContent.replace(/\s+/g, " ").trim().slice(0, 200);
      const atsUrl = extractAtsHrefInside(detailContainer);

      if (titleText && (companyText || atsUrl)) {
        extracted.push({
          observeEl: detailHeading,
          anchorEl: detailHeading,
          surface: "detail_pane",
          item: {
            url: atsUrl || undefined,
            company: companyText || undefined,
            title: titleText,
          },
        });
      }
    }

    return extracted;
  }

  function extractIndeedCards() {
    const extracted = [];

    // 1. Search result cards
    const cards = document.querySelectorAll("[data-jk], .job_seen_beacon");
    const seen = new Set();
    for (const card of cards) {
      if (seen.has(card)) continue;
      seen.add(card);

      const titleEl = card.querySelector("h2.jobTitle a span[title], h2.jobTitle a, a.jcs-JobTitle");
      const companyEl = card.querySelector('[data-testid="company-name"], .companyName');
      const locEl = card.querySelector('[data-testid="text-location"], .companyLocation');

      if (!titleEl || !companyEl) continue;
      const titleText = (titleEl.getAttribute("title") || titleEl.textContent || "")
        .replace(/\s+/g, " ")
        .trim()
        .slice(0, 200);
      const companyText = companyEl.textContent.replace(/\s+/g, " ").trim().slice(0, 120);
      const locText = locEl ? locEl.textContent.replace(/\s+/g, " ").trim().slice(0, 120) : "";
      const anchorEl = card.querySelector("h2.jobTitle") || titleEl;

      if (titleText && companyText) {
        extracted.push({
          observeEl: card,
          anchorEl,
          surface: "list_card",
          item: { company: companyText, title: titleText, location: locText },
        });
      }
    }

    // 2. Detail pane / /viewjob page
    const detailHeading =
      document.querySelector('[data-testid="jobsearch-JobInfoHeader-title"]') ||
      document.querySelector("#jobsearch-ViewjobPaneWrapper h1, #jobsearch-ViewjobPaneWrapper h2") ||
      document.querySelector("h1.jobsearch-JobInfoHeader-title");

    if (detailHeading && detailHeading.textContent.trim()) {
      const container =
        detailHeading.closest("#jobsearch-ViewjobPaneWrapper, .jobsearch-JobComponent") || document;
      const companyEl = container.querySelector('[data-testid="inlineHeader-companyName"], .jobsearch-CompanyInfoContainer a');
      const titleText = detailHeading.textContent.replace(/\s+/g, " ").trim().slice(0, 200);
      const companyText = companyEl ? companyEl.textContent.replace(/\s+/g, " ").trim().slice(0, 120) : "";
      const atsUrl = extractAtsHrefInside(container);

      if (titleText && (companyText || atsUrl)) {
        extracted.push({
          observeEl: detailHeading,
          anchorEl: detailHeading,
          surface: "detail_pane",
          item: {
            url: atsUrl || undefined,
            company: companyText || undefined,
            title: titleText,
          },
        });
      }
    }

    return extracted;
  }

  function ensureIntersectionObserver() {
    if (intersectionObserver) return intersectionObserver;
    intersectionObserver = new IntersectionObserver(
      (entries) => {
        if (!currentPrefs.badgesEnabled) return;
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          const meta = observedElements.get(entry.target);
          intersectionObserver.unobserve(entry.target);
          if (!meta) continue;
          queueCardForLookup(meta);
        }
      },
      { rootMargin: "0px" }
    );
    return intersectionObserver;
  }

  function queueCardForLookup(meta) {
    if (pendingCards.has(meta.sig)) return;
    pendingCards.set(meta.sig, {
      client_id: `c_${++cardSeq}`,
      ...meta,
    });

    if (pendingCards.size >= MAX_BATCH_CARDS) {
      if (flushTimer) {
        clearTimeout(flushTimer);
        flushTimer = null;
      }
      flushPendingCards();
    } else if (!flushTimer) {
      flushTimer = setTimeout(() => {
        flushTimer = null;
        flushPendingCards();
      }, FLUSH_DEBOUNCE_MS);
    }
  }

  async function flushPendingCards() {
    if (!currentPrefs.badgesEnabled || !pendingCards.size) return;

    const batch = Array.from(pendingCards.values()).slice(0, MAX_BATCH_CARDS);
    for (const entry of batch) {
      pendingCards.delete(entry.sig);
    }

    const host = window.location.hostname.toLowerCase();
    const surface = host.includes("indeed.") ? "indeed" : "linkedin";
    const wireItems = batch.map((b) => ({
      client_id: b.client_id,
      ...b.item,
    }));

    try {
      const resp = await chrome.runtime.sendMessage({
        type: "BATCH_LOOKUP",
        surface,
        items: wireItems,
      });

      if (!currentPrefs.badgesEnabled || !resp || !resp.ok || !Array.isArray(resp.results)) {
        return;
      }

      const byClientId = new Map(resp.results.map((r) => [r.client_id, r]));
      for (const entry of batch) {
        if (!entry.anchorEl?.isConnected || entry.anchorEl.getAttribute("data-ghostless-sig") !== entry.sig) continue;
        const result = byClientId.get(entry.client_id);
        if (!result) continue;

        const hasMatch = Boolean(result.job || result.company_index);
        // Zero-clutter rule: search list cards stay silent when unmatched
        if (entry.surface === "list_card" && !hasMatch) {
          continue;
        }

        const payload = {
          apiBase: resp.apiBase || currentPrefs.apiBase,
          job: result.job || null,
          company_index: result.company_index || null,
          confidence: result.match_confidence,
          fallbackCompany: entry.item.company || "",
          fallbackTitle: entry.item.title || "",
        };
        mountBadge(entry.anchorEl, payload);
      }
    } catch {
      // Silent failure keeps host job board untouched
    }

    // Drain remainder if queue had > 25 items
    if (pendingCards.size > 0) {
      flushTimer = setTimeout(() => {
        flushTimer = null;
        flushPendingCards();
      }, FLUSH_DEBOUNCE_MS);
    }
  }

  function scanAggregatorPage(kind) {
    if (!currentPrefs.badgesEnabled) return;
    const cards = kind === "indeed" ? extractIndeedCards() : extractLinkedInCards();
    const io = ensureIntersectionObserver();

    for (const card of cards) {
      const sig = `${kind}:${hashString(
        `${card.surface}|${card.item.url || ""}|${card.item.company || ""}|${card.item.title || ""}|${card.item.location || ""}`
      )}`;
      if (card.anchorEl.getAttribute("data-ghostless-sig") === sig) continue;
      card.anchorEl.setAttribute("data-ghostless-sig", sig);

      // Remove stale badge next to anchor if route changed inside same DOM node
      const nextSib = card.anchorEl.nextElementSibling;
      if (nextSib && nextSib.getAttribute("data-ghostless-badge") === "1") {
        nextSib.remove();
      }

      const meta = { ...card, sig };
      if (card.surface === "detail_pane") {
        // Detail pane is immediately visible; queue directly
        queueCardForLookup(meta);
      } else {
        observedElements.set(card.observeEl, meta);
        io.observe(card.observeEl);
      }
    }
  }

  /* ------------------------------------------------------------------ */
  /* Lifecycle, SPA Route Transitions & Preference Sync                 */
  /* ------------------------------------------------------------------ */

  function detectSurface() {
    const host = window.location.hostname.toLowerCase();
    if (DIRECT_ATS_HOSTS[host]) return "direct_ats";
    if (host.endsWith(".myworkdayjobs.com")) return "workday";
    if ((host === "www.linkedin.com" || host === "linkedin.com") && location.pathname.startsWith("/jobs/")) return "linkedin";
    if (host === "www.indeed.com" || host === "indeed.com" || host === "in.indeed.com") return "indeed";
    return "unknown";
  }

  function runCurrentSurfaceScan() {
    if (!currentPrefs.badgesEnabled) return;
    const surface = detectSurface();
    if (surface === "direct_ats") {
      runDirectAtsPage();
    } else if (surface === "workday") {
      runWorkdaySafeMode();
    } else if (surface === "linkedin" || surface === "indeed") {
      scanAggregatorPage(surface);
    }
  }

  function startObservers() {
    if (!mutationObserver) {
      mutationObserver = new MutationObserver(() => {
        if (!currentPrefs.badgesEnabled) return;
        if (mutationTimer) clearTimeout(mutationTimer);
        mutationTimer = setTimeout(() => {
          mutationTimer = null;
          runCurrentSurfaceScan();
        }, MUTATION_DEBOUNCE_MS);
      });
      if (document.body) {
        mutationObserver.observe(document.body, { childList: true, subtree: true });
      }
    }

    // SPA route transition watcher (LinkedIn, Indeed, Ashby, Workday)
    window.addEventListener("popstate", () => {
      setTimeout(runCurrentSurfaceScan, 250);
    });

    setInterval(() => {
      if (window.location.href !== lastUrl) {
        lastUrl = window.location.href;
        if (currentPrefs.badgesEnabled) {
          setTimeout(runCurrentSurfaceScan, 300);
        }
      }
    }, 500);
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.type !== "PREFS_UPDATED" || !msg.prefs) return;
    const prevEnabled = currentPrefs.badgesEnabled;
    const changedBase = currentPrefs.apiBase !== msg.prefs.apiBase;
    currentPrefs = { ...currentPrefs, ...msg.prefs };
    if (!currentPrefs.badgesEnabled || changedBase) {
      pendingCards.clear();
      intersectionObserver?.disconnect();
      removeAllBadges();
    }
    if (currentPrefs.badgesEnabled && (!prevEnabled || changedBase)) {
      runCurrentSurfaceScan();
    }
  });

  async function bootstrap() {
    try {
      const resp = await chrome.runtime.sendMessage({ type: "GET_PREFS" });
      if (resp && resp.ok && resp.prefs) {
        currentPrefs = { ...currentPrefs, ...resp.prefs };
      }
    } catch {
      // Proceed with defaults
    }

    startObservers();
    if (currentPrefs.badgesEnabled) {
      runCurrentSurfaceScan();
    }
  }

  bootstrap();
})();
