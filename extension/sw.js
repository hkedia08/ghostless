/**
 * Ghostless MV3 Background Service Worker
 *
 * Security invariants:
 * - Only accepts messages from chrome.runtime.id
 * - Only fetches from strictly allowlisted Ghostless API bases
 * - Zero cookies / zero credentials ('omit'), zero referrer leakage
 * - Never performs requests to LinkedIn, Indeed, or Workday
 */

const EXT_VERSION = "1.0.0";
const DEFAULT_API_BASE = "https://getghostless.vercel.app";
const ALLOWED_API_BASES = new Set([
  "https://getghostless.vercel.app",
  "https://getghostless.com",
]);

const CACHE_TTL_MS = 15 * 60 * 1000;
const MAX_CACHE_ENTRIES = 500;
const COALESCE_DELAY_MS = 400;
const MAX_BATCH_SIZE = 25;
const PREFS_KEY = "ghostless_prefs_v1";
const CACHE_PREFIX = "gl_cache_v1:";

const DISCLAIMER =
  "ATS timestamp signal, not proof of fake jobs. A refresh can be an edit. Confirm availability with the employer.";

const ATS_HOSTS = {
  "boards.greenhouse.io": "greenhouse",
  "job-boards.greenhouse.io": "greenhouse",
  "jobs.ashbyhq.com": "ashby",
  "jobs.lever.co": "lever",
  "jobs.smartrecruiters.com": "smartrecruiters",
};

const UUID_RE = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;
const NUMERIC_RE = /^[0-9]{1,30}$/;
const SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/;

// Volatile L1 maps (rebuilt naturally when service worker wakes)
const inFlightChecks = new Map();
const memCache = new Map();
let rateLimitUntil = 0;
// Batch coalescer state
const pendingBatchQueue = [];
let batchFlushTimer = null;

/* ------------------------------------------------------------------ */
/* Preferences                                                        */
/* ------------------------------------------------------------------ */

function sanitizeApiBase(candidate) {
  if (typeof candidate === "string") {
    const trimmed = candidate.trim().replace(/\/+$/, "");
    if (ALLOWED_API_BASES.has(trimmed)) {
      return trimmed;
    }
  }
  return DEFAULT_API_BASE;
}

async function getPrefs() {
  const defaults = {
    apiBase: DEFAULT_API_BASE,
    badgesEnabled: true,
    ghostsFlaggedCount: 0,
    milestoneDismissed: false,
  };
  try {
    const stored = await chrome.storage.local.get(PREFS_KEY);
    const raw = stored && stored[PREFS_KEY] ? stored[PREFS_KEY] : {};
    return {
      apiBase: sanitizeApiBase(raw.apiBase),
      badgesEnabled: typeof raw.badgesEnabled === "boolean" ? raw.badgesEnabled : true,
      ghostsFlaggedCount: Number.isFinite(raw.ghostsFlaggedCount) ? raw.ghostsFlaggedCount : 0,
      milestoneDismissed: Boolean(raw.milestoneDismissed),
    };
  } catch {
    return defaults;
  }
}

async function setPrefs(patch) {
  const current = await getPrefs();
  const next = {
    apiBase: patch && "apiBase" in patch ? sanitizeApiBase(patch.apiBase) : current.apiBase,
    badgesEnabled:
      patch && typeof patch.badgesEnabled === "boolean"
        ? patch.badgesEnabled
        : current.badgesEnabled,
    ghostsFlaggedCount:
      patch && Number.isFinite(patch.ghostsFlaggedCount)
        ? Math.max(0, Math.floor(patch.ghostsFlaggedCount))
        : current.ghostsFlaggedCount,
    milestoneDismissed:
      patch && typeof patch.milestoneDismissed === "boolean"
        ? patch.milestoneDismissed
        : current.milestoneDismissed,
  };
  await chrome.storage.local.set({ [PREFS_KEY]: next });

  if (next.apiBase !== current.apiBase) {
    await clearSessionCache();
  }

  // Notify tabs when badge toggle or API base changes
  if (next.badgesEnabled !== current.badgesEnabled || next.apiBase !== current.apiBase) {
    broadcastPrefsUpdate(next);
  }
  return next;
}

async function broadcastPrefsUpdate(prefs) {
  try {
    const tabs = await chrome.tabs.query({});
    for (const tab of tabs) {
      if (tab.id != null) {
        chrome.tabs.sendMessage(tab.id, { type: "PREFS_UPDATED", prefs }).catch(() => {});
      }
    }
  } catch {
    // Non-fatal: activeTab only provides URLs on user action, tabs.query({}) may return minimal entries
  }
}

/* ------------------------------------------------------------------ */
/* Session Storage Cache (15-min TTL, LRU capped at 500 entries)      */
/* ------------------------------------------------------------------ */

function sessionArea() {
  return chrome.storage && chrome.storage.session ? chrome.storage.session : null;
}

async function cacheGet(key) {
  const fullKey = CACHE_PREFIX + key;
  const now = Date.now();
  const memHit = memCache.get(fullKey);
  if (memHit) {
    if (memHit.exp > now) return memHit.val;
    memCache.delete(fullKey);
  }
  const area = sessionArea();
  if (!area) return null;
  try {
    const data = await area.get(fullKey);
    const entry = data && data[fullKey];
    if (entry && entry.exp > now) {
      memCache.set(fullKey, entry);
      return entry.val;
    }
    if (entry) {
      area.remove(fullKey).catch(() => {});
    }
  } catch {
    // Ignore storage read issues
  }
  return null;
}

async function cacheSet(key, val, ttlMs = CACHE_TTL_MS) {
  const fullKey = CACHE_PREFIX + key;
  const entry = { val, exp: Date.now() + ttlMs, ts: Date.now() };
  memCache.set(fullKey, entry);
  if (memCache.size > MAX_CACHE_ENTRIES) {
    const firstKey = memCache.keys().next().value;
    if (firstKey) memCache.delete(firstKey);
  }
  const area = sessionArea();
  if (!area) return;
  try {
    await area.set({ [fullKey]: entry });
    pruneSessionCacheIfNeeded(area).catch(() => {});
  } catch {
    // Ignore quota errors
  }
}

async function pruneSessionCacheIfNeeded(area) {
  const all = await area.get(null);
  const cacheEntries = [];
  const now = Date.now();
  const toRemove = [];
  for (const [k, v] of Object.entries(all)) {
    if (!k.startsWith(CACHE_PREFIX)) continue;
    if (!v || !v.exp || v.exp <= now) {
      toRemove.push(k);
    } else {
      cacheEntries.push([k, v.ts || 0]);
    }
  }
  if (cacheEntries.length > MAX_CACHE_ENTRIES) {
    cacheEntries.sort((a, b) => a[1] - b[1]);
    const excess = cacheEntries.length - MAX_CACHE_ENTRIES;
    for (let i = 0; i < excess; i++) {
      toRemove.push(cacheEntries[i][0]);
    }
  }
  if (toRemove.length > 0) {
    await area.remove(toRemove);
  }
}

async function clearSessionCache() {
  memCache.clear();
  const area = sessionArea();
  if (!area) return;
  try {
    const all = await area.get(null);
    const keys = Object.keys(all).filter((k) => k.startsWith(CACHE_PREFIX));
    if (keys.length > 0) {
      await area.remove(keys);
    }
  } catch {
    // Ignore
  }
}

/* ------------------------------------------------------------------ */
/* ATS URL Parsing & Normalization Helpers                            */
/* ------------------------------------------------------------------ */

function parseAtsUrl(rawUrl) {
  if (typeof rawUrl !== "string") return null;
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 2048 || /[\s\\<>"\x00-\x1f\x7f]/.test(trimmed)) {
    return null;
  }
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:" || parsed.port || parsed.username || parsed.password) return null;
  const host = parsed.hostname.toLowerCase();
  const ats = ATS_HOSTS[host];
  const segments = parsed.pathname.replace(/\/+$/, "").split("/").filter(Boolean);

  if (ats === "greenhouse" && segments.length >= 3 && segments[1] === "jobs") {
    const slug = segments[0];
    const jobId = segments[2];
    if (SLUG_RE.test(slug) && NUMERIC_RE.test(jobId)) {
      return {
        ats: "greenhouse",
        slug,
        job_id: jobId,
        canonical_url: `https://job-boards.greenhouse.io/${slug}/jobs/${jobId}`,
      };
    }
  }

  if ((ats === "ashby" || ats === "lever") && segments.length >= 2) {
    const slug = segments[0];
    const jobId = segments[1];
    if (SLUG_RE.test(slug) && UUID_RE.test(jobId)) {
      const canonicalHost = ats === "ashby" ? "jobs.ashbyhq.com" : "jobs.lever.co";
      return {
        ats,
        slug,
        job_id: jobId.toLowerCase(),
        canonical_url: `https://${canonicalHost}/${slug}/${jobId.toLowerCase()}`,
      };
    }
  }

  if (ats === "smartrecruiters" && segments.length >= 2) {
    const slug = segments[0];
    const rawId = segments[1];
    const jobId = /^[0-9]+-[A-Za-z0-9-]+$/.test(rawId) ? rawId.split("-")[0] : rawId;
    if (SLUG_RE.test(slug) && NUMERIC_RE.test(jobId)) {
      return {
        ats: "smartrecruiters",
        slug,
        job_id: jobId,
        canonical_url: `https://jobs.smartrecruiters.com/${slug}/${jobId}`,
      };
    }
  }

  return null;
}

/* ------------------------------------------------------------------ */
/* Safe Fetch Wrapper                                                 */
/* ------------------------------------------------------------------ */

async function safeApiFetch(url, options = {}) {
  const parsed = new URL(url);
  if (!ALLOWED_API_BASES.has(parsed.origin) || !parsed.pathname.startsWith("/api/ext/")) {
    throw new Error("Blocked non-allowlisted API origin");
  }
  if (Date.now() < rateLimitUntil) {
    return { status: 429, ok: false, rateLimited: true, json: null };
  }

  const headers = {
    Accept: "application/json",
    "X-Ghostless-Ext-Version": EXT_VERSION,
    ...(options.headers || {}),
  };

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), options.timeoutMs || 10000);

  try {
    const resp = await fetch(url, {
      method: options.method || "GET",
      headers,
      body: options.body,
      credentials: "omit",
      redirect: "error",
      referrerPolicy: "no-referrer",
      signal: controller.signal,
    });

    if (resp.status === 429) {
      const retryAfterSec = parseInt(resp.headers.get("Retry-After") || "60", 10);
      rateLimitUntil = Date.now() + Math.min(Math.max(retryAfterSec || 60, 15), 300) * 1000;
      return { status: 429, ok: false, rateLimited: true, json: null };
    }

    let json = null;
    const contentType = resp.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      try {
        json = await resp.json();
      } catch {
        json = null;
      }
    }
    return { status: resp.status, ok: resp.ok, rateLimited: false, json };
  } catch (err) {
    return { status: 0, ok: false, rateLimited: false, networkError: String(err && err.message ? err.message : err), json: null };
  } finally {
    clearTimeout(timeoutId);
  }
}

async function handleCheckUrl(msg) {
  const prefs = await getPrefs();
  const apiBase = prefs.apiBase;

  let target = null;
  if (msg.ats && msg.slug && msg.job_id) {
    const ats = String(msg.ats).toLowerCase();
    const slug = String(msg.slug);
    const jobId = String(msg.job_id);
    const validId = ats === "ashby" || ats === "lever" ? UUID_RE.test(jobId) : NUMERIC_RE.test(jobId);
    if (["greenhouse", "ashby", "lever", "smartrecruiters"].includes(ats) && SLUG_RE.test(slug) && validId) {
      const canonicalHosts = {
        greenhouse: `https://job-boards.greenhouse.io/${slug}/jobs/${jobId}`,
        ashby: `https://jobs.ashbyhq.com/${slug}/${jobId}`,
        lever: `https://jobs.lever.co/${slug}/${jobId}`,
        smartrecruiters: `https://jobs.smartrecruiters.com/${slug}/${jobId}`,
      };
      target = { ats, slug, job_id: jobId, canonical_url: canonicalHosts[ats] };
    }
  } else if (msg.url) {
    target = parseAtsUrl(msg.url);
  }

  if (!target) {
    return {
      ok: false,
      unsupported: true,
      apiBase,
      error:
        "Unsupported job link. Paste a direct Greenhouse, Ashby, Lever, or SmartRecruiters posting URL (or click Apply on LinkedIn/Indeed).",
    };
  }

  const cacheKey = `check:${apiBase}:${target.ats}:${target.slug.toLowerCase()}:${target.job_id.toLowerCase()}`;
  const cached = await cacheGet(cacheKey);
  if (cached) {
    return { ...cached, cached: true };
  }

  if (inFlightChecks.has(cacheKey)) {
    return inFlightChecks.get(cacheKey);
  }

  const promise = (async () => {
    const path = `/check/${target.ats}/${target.slug}/${target.job_id}`;
    const resp = await safeApiFetch(`${apiBase}/api/ext${path}`);
    if (!resp.ok || !resp.json?.job) {
      return {
        ok: false,
        apiBase,
        rateLimited: resp.rateLimited,
        error: resp.rateLimited ? "Rate limited — try again in a minute." : "Could not verify this listing right now.",
        fallback_receipt_url: apiBase + path,
      };
    }
    const result = {
      ok: true,
      apiBase,
      disclaimer: resp.json.disclaimer || DISCLAIMER,
      job: normalizeJobRecord(resp.json.job, apiBase),
      company_index: normalizeCompany(resp.json.company_index, apiBase),
    };
    await cacheSet(cacheKey, result);
    return result;
  })().finally(() => inFlightChecks.delete(cacheKey));
  inFlightChecks.set(cacheKey, promise);
  return promise;
}

function normalizeJobRecord(job, apiBase) {
  const path = `/check/${job.ats}/${job.slug}/${job.job_id}`;
  const receipt = hasReceiptId(job) ? apiBase + path : "";
  return { ...job, receipt_url: receipt, card_png_url: receipt ? `${receipt}/card.png` : "" };
}

function hasReceiptId(job) {
  if (!SLUG_RE.test(job.slug)) return false;
  if (job.ats === "ashby" || job.ats === "lever") return UUID_RE.test(job.job_id);
  return (job.ats === "greenhouse" || job.ats === "smartrecruiters") && NUMERIC_RE.test(job.job_id);
}

function normalizeCompany(company, apiBase) {
  if (!company || !SLUG_RE.test(company.slug)) return null;
  return { ...company, profile_url: `${apiBase}/companies/${company.slug}` };
}

/* ------------------------------------------------------------------ */
/* BATCH_LOOKUP Flow (400ms Coalescing + Session Cache)               */
/* ------------------------------------------------------------------ */

function itemCacheKey(apiBase, item) {
  return JSON.stringify([apiBase, item.url, item.company, item.title, item.location]);
}

function sanitizeBatchItem(raw, idx) {
  const cleanStr = (v, maxLen) =>
    typeof v === "string"
      ? v.replace(/[\x00-\x1f\x7f]/g, " ").trim().slice(0, maxLen)
      : "";
  const rawId = cleanStr(raw && raw.client_id, 32).replace(/[^A-Za-z0-9_-]/g, "");
  return {
    client_id: rawId || `c_${idx}`,
    url: parseAtsUrl(raw?.url)?.canonical_url,
    company: cleanStr(raw && raw.company, 120) || undefined,
    title: cleanStr(raw && raw.title, 200) || undefined,
    location: cleanStr(raw && raw.location, 120) || undefined,
  };
}

async function handleBatchLookup(msg) {
  const prefs = await getPrefs();
  const apiBase = prefs.apiBase;
  const rawItems = Array.isArray(msg.items) ? msg.items.slice(0, MAX_BATCH_SIZE) : [];
  if (!rawItems.length) {
    return { ok: true, apiBase, disclaimer: DISCLAIMER, results: [] };
  }

  const surface = ["ats", "linkedin", "indeed", "workday", "popup"].includes(msg.surface)
    ? msg.surface
    : "linkedin";

  const sanitized = rawItems.map(sanitizeBatchItem);
  const resultsById = new Map();
  const uncached = [];

  for (const item of sanitized) {
    const key = itemCacheKey(apiBase, item);
    const hit = await cacheGet(key);
    if (hit) {
      resultsById.set(item.client_id, { ...hit, client_id: item.client_id });
    } else {
      uncached.push({ item, cacheKey: key });
    }
  }

  if (!uncached.length) {
    return {
      ok: true,
      apiBase,
      cached: true,
      disclaimer: DISCLAIMER,
      results: sanitized.map((it) => resultsById.get(it.client_id)),
    };
  }

  // Enqueue into the 400ms coalescer
  const fetched = await enqueueCoalescedLookup(apiBase, surface, uncached);
  if (!fetched.ok) {
    return {
      ok: false,
      apiBase,
      rateLimited: fetched.rateLimited,
      error: fetched.error || "Lookup failed",
      results: sanitized.map((it) => resultsById.get(it.client_id)).filter(Boolean),
    };
  }

  for (const entry of uncached) {
    const res = fetched.byCacheKey.get(entry.cacheKey) || {
      match_confidence: "none",
      match_method: "unmatched",
      needs_live_check: false,
      job: null,
      company_index: null,
    };
    resultsById.set(entry.item.client_id, { ...res, client_id: entry.item.client_id });
  }

  return {
    ok: true,
    apiBase,
    index_generated_at: fetched.index_generated_at || null,
    disclaimer: fetched.disclaimer || DISCLAIMER,
    results: sanitized.map((it) => resultsById.get(it.client_id)),
  };
}

function enqueueCoalescedLookup(apiBase, surface, entries) {
  return new Promise((resolve) => {
    pendingBatchQueue.push({ apiBase, surface, entries, resolve });

    const totalQueued = pendingBatchQueue.reduce((acc, q) => acc + q.entries.length, 0);
    if (totalQueued >= MAX_BATCH_SIZE) {
      if (batchFlushTimer) {
        clearTimeout(batchFlushTimer);
        batchFlushTimer = null;
      }
      flushPendingBatches();
    } else if (!batchFlushTimer) {
      batchFlushTimer = setTimeout(() => {
        batchFlushTimer = null;
        flushPendingBatches();
      }, COALESCE_DELAY_MS);
    }
  });
}

async function flushPendingBatches() {
  if (!pendingBatchQueue.length) return;
  const batch = pendingBatchQueue.splice(0, pendingBatchQueue.length);

  // Group queued calls by apiBase
  const byBase = new Map();
  for (const req of batch) {
    if (!byBase.has(req.apiBase)) byBase.set(req.apiBase, []);
    byBase.get(req.apiBase).push(req);
  }

  for (const [apiBase, requests] of byBase.entries()) {
    // Deduplicate identical items across coalesced callers
    const uniqueByKey = new Map();
    let surface = requests[0].surface;
    for (const req of requests) {
      for (const entry of req.entries) {
        if (!uniqueByKey.has(entry.cacheKey)) {
          uniqueByKey.set(entry.cacheKey, entry.item);
        }
      }
    }

    const uniqueEntries = Array.from(uniqueByKey.entries());
    const combinedMap = new Map();
    let indexGeneratedAt = null;
    let disclaimer = DISCLAIMER;
    let failed = null;

    // Slice into chunks of at most MAX_BATCH_SIZE (25)
    for (let offset = 0; offset < uniqueEntries.length; offset += MAX_BATCH_SIZE) {
      const slice = uniqueEntries.slice(offset, offset + MAX_BATCH_SIZE);
      const wireItems = slice.map(([_, item], idx) => ({
        ...item,
        client_id: `q_${idx}`,
      }));

      const chunkResult = await executeBatchChunk(apiBase, surface, wireItems);
      if (!chunkResult.ok) {
        failed = chunkResult;
        break;
      }
      if (chunkResult.index_generated_at) indexGeneratedAt = chunkResult.index_generated_at;
      if (chunkResult.disclaimer) disclaimer = chunkResult.disclaimer;

      const resultLookup = new Map(
        (chunkResult.results || []).map((r) => [r.client_id, r])
      );
      for (let i = 0; i < slice.length; i++) {
        const [cacheKey] = slice[i];
        const rawRes = resultLookup.get(`q_${i}`) || {
          match_confidence: "none",
          match_method: "unmatched",
          needs_live_check: false,
          job: null,
          company_index: null,
        };
        const normalizedRes = {
          match_confidence: rawRes.match_confidence || "none",
          match_method: rawRes.match_method || "unmatched",
          needs_live_check: Boolean(rawRes.needs_live_check),
          ats_target: rawRes.ats_target || null,
          job: rawRes.job ? normalizeJobRecord(rawRes.job, apiBase) : null,
          company_index: normalizeCompany(rawRes.company_index, apiBase),
        };
        combinedMap.set(cacheKey, normalizedRes);
        // Cache matched and unmatched entries for 15 minutes
        await cacheSet(cacheKey, normalizedRes);
      }
    }

    for (const req of requests) {
      if (failed) {
        req.resolve({ ok: false, rateLimited: failed.rateLimited, error: failed.error });
      } else {
        req.resolve({
          ok: true,
          index_generated_at: indexGeneratedAt,
          disclaimer,
          byCacheKey: combinedMap,
        });
      }
    }
  }
}

/* ------------------------------------------------------------------ */
/* Extension API transport                                             */
/* ------------------------------------------------------------------ */

async function executeBatchChunk(apiBase, surface, items) {
  const body = JSON.stringify({ surface, items });
  if (new TextEncoder().encode(body).length > 16384) {
    const mid = Math.ceil(items.length / 2);
    const left = await executeBatchChunk(apiBase, surface, items.slice(0, mid));
    if (!left.ok) return left;
    const right = await executeBatchChunk(apiBase, surface, items.slice(mid));
    if (!right.ok) return right;
    return { ...left, results: [...left.results, ...right.results] };
  }
  const resp = await safeApiFetch(`${apiBase}/api/ext/lookup`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body,
  });
  if (!resp.ok || !Array.isArray(resp.json?.results)) {
    return { ok: false, rateLimited: resp.rateLimited, error: "Listing lookup unavailable" };
  }
  return { ...resp.json, ok: true };
}

/* ------------------------------------------------------------------ */
/* Message Router (Strict sender.id Verification)                     */
/* ------------------------------------------------------------------ */

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!sender || sender.id !== chrome.runtime.id) {
    return false;
  }
  if (!message || typeof message !== "object" || typeof message.type !== "string") {
    sendResponse({ ok: false, error: "Invalid message" });
    return false;
  }

  (async () => {
    switch (message.type) {
      case "BATCH_LOOKUP":
        return handleBatchLookup(message);
      case "CHECK_URL":
        return handleCheckUrl(message);
      case "GET_PREFS":
        return { ok: true, prefs: await getPrefs() };
      case "SET_PREFS":
        return { ok: true, prefs: await setPrefs(message.patch || {}) };
      case "INCREMENT_FLAGGED": {
        const cur = await getPrefs();
        const updated = await setPrefs({ ghostsFlaggedCount: cur.ghostsFlaggedCount + 1 });
        return { ok: true, ghostsFlaggedCount: updated.ghostsFlaggedCount };
      }
      case "CLEAR_CACHE":
        await clearSessionCache();
        return { ok: true };
      default:
        return { ok: false, error: "Unknown action" };
    }
  })()
    .then((res) => sendResponse(res))
    .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));

  return true; // Async sendResponse
});

chrome.runtime.onStartup.addListener(() => {
  const area = sessionArea();
  if (area) {
    pruneSessionCacheIfNeeded(area).catch(() => {});
  }
});
