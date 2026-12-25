// Shared by the module entry points and Chrome's isolated, classic content scripts.
globalThis.GhostlessAts = (() => {
  "use strict";

  const hosts = Object.freeze({
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.ashbyhq.com": "ashby",
    "jobs.lever.co": "lever",
    "jobs.smartrecruiters.com": "smartrecruiters",
  });
  const SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/;
  const UUID_RE = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;
  const NUMERIC_RE = /^[0-9]{1,30}$/;

  function target(ats, slug, id) {
    const pattern = ats === "ashby" || ats === "lever" ? UUID_RE : NUMERIC_RE;
    if (typeof ats !== "string" || typeof slug !== "string" || !SLUG_RE.test(slug) ||
        typeof id !== "string" || !pattern.test(id)) return null;
    const job_id = id.toLowerCase();
    const paths = {
      greenhouse: `job-boards.greenhouse.io/${slug}/jobs/${job_id}`,
      ashby: `jobs.ashbyhq.com/${slug}/${job_id}`,
      lever: `jobs.lever.co/${slug}/${job_id}`,
      smartrecruiters: `jobs.smartrecruiters.com/${slug}/${job_id}`,
    };
    if (!Object.hasOwn(paths, ats)) return null;
    return { ats, slug, job_id, canonical_url: `https://${paths[ats]}` };
  }

  function parseAtsUrl(raw) {
    if (typeof raw !== "string" || raw.length > 2048 || /[\s\\<>"\x00-\x1f\x7f]/.test(raw)) return null;
    // Inspect the original authority and path before URL can collapse ports, dot segments or escapes.
    const match = /^https:\/\/([a-z0-9.-]+)(\/[a-z0-9._/-]+)(?:[?#].*)?$/i.exec(raw);
    if (!match) return null;
    const ats = hosts[match[1].toLowerCase()];
    const parts = match[2].replace(/\/$/, "").split("/");
    const [, slug, segment, suffix] = parts;
    let id = segment;
    if (ats === "greenhouse") {
      if (parts.length !== 4 || segment !== "jobs") return null;
      id = suffix;
    } else if (ats === "smartrecruiters") {
      if (parts.length !== 3) return null;
      if (/^[0-9]+-[A-Za-z0-9-]+$/.test(segment)) id = segment.split("-")[0];
    } else if (ats === "lever" || ats === "ashby") {
      const application = ats === "lever" ? "apply" : "application";
      if (parts.length !== 3 && !(parts.length === 4 && suffix === application)) return null;
    } else {
      return null;
    }
    const job = target(ats, slug, id);
    if (!job) return null;
    return { ...job, canFill: ats === "greenhouse" || (ats === "lever" && suffix === "apply") };
  }

  return Object.freeze({ hosts, SLUG_RE, parseAtsUrl, target });
})();
