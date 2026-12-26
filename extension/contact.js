// Isolated top frame only. A popup connection owns exactly one review of one form.
(() => {
  "use strict";

  const fields = {
    first_name: { labels: ["first name"], autocomplete: "given-name", type: "text" },
    last_name: { labels: ["last name"], autocomplete: "family-name", type: "text" },
    name: { labels: ["full name"], autocomplete: "name", type: "text" },
    email: { labels: ["email", "email address"], autocomplete: "email", type: "email" },
    phone: { labels: ["phone", "phone number"], autocomplete: "tel", type: "tel" },
  };

  function applicationForm() {
    const forms = document.querySelectorAll("form#application_form, form#application-form");
    if (forms.length !== 1) return null;
    const form = forms[0];
    if (!(form instanceof HTMLFormElement) || !form.parentElement) return null;
    const method = form.getAttribute("method")?.toLowerCase();
    const credential = 'input[type="password"], [autocomplete~="username" i], [autocomplete~="current-password" i], ' +
      '[autocomplete~="new-password" i], [autocomplete~="one-time-code" i]';
    if ((method && method !== "post") || form.hasAttribute("target") || form.querySelector(`${credential}, [formaction]`)) {
      return null;
    }
    const action = form.getAttribute("action");
    if (action) {
      let url;
      try {
        url = new URL(action, document.baseURI);
      } catch {
        return null;
      }
      if (method !== "post" || url.origin !== location.origin || url.username || url.password ||
          url.pathname.replace(/\/$/, "") !== location.pathname.replace(/\/$/, "")) return null;
    }
    return form;
  }

  function labelText(text) {
    return text.trim().toLowerCase().replace(/\s+/g, " ").replace(/\s*\*$/, "");
  }

  function contactInput(form, key, greenhouse) {
    const name = `[name="${key}"]`;
    const matches = form.querySelectorAll(greenhouse ? `${name}, [name="job_application[${key}]"]` : name);
    if (matches.length !== 1) return null;
    const input = matches[0];
    if (!(input instanceof HTMLInputElement) || input.form !== form ||
        input.closest("fieldset, [role=group], [contenteditable], #custom_fields, #eeoc_fields") ||
        input.matches("[form], [list], [aria-labelledby], [role]")) return null;
    if ((greenhouse || input.id) && (input.id !== key || document.querySelectorAll(`#${key}`).length !== 1)) {
      return null;
    }
    const spec = fields[key];
    const type = (input.getAttribute("type") || "text").toLowerCase();
    const autocomplete = input.getAttribute("autocomplete")?.toLowerCase();
    if ((type !== "text" && type !== spec.type) ||
        (autocomplete && autocomplete !== "on" && autocomplete !== spec.autocomplete)) return null;
    if (input.labels?.length !== 1 || !form.contains(input.labels[0])) return null;
    const label = input.labels[0];
    if (!spec.labels.includes(labelText(label.textContent)) || !spec.labels.includes(labelText(label.innerText))) return null;
    for (const attr of ["aria-label", "placeholder", "title"]) {
      const text = input.getAttribute(attr);
      if (text && !spec.labels.includes(labelText(text))) return null;
    }
    return input;
  }

  function visible(node) {
    return !node.closest('[hidden], [inert], [aria-hidden="true" i], [aria-disabled="true" i], [aria-readonly="true" i]') &&
      node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
  }

  function available(input) {
    if (input.matches(":disabled, [readonly], [tabindex='-1']") || !visible(input) || !visible(input.labels[0])) {
      return false;
    }
    const { x, y, width, height } = input.getBoundingClientRect();
    return width >= 32 && height >= 12 && document.elementFromPoint(x + width / 2, y + height / 2) === input &&
      input.value === "";
  }

  function scan(ats) {
    const form = applicationForm();
    const greenhouse = ats === "greenhouse";
    if (!form || (!greenhouse && form.id !== "application-form")) return null;
    const keys = greenhouse ? ["first_name", "last_name", "email", "phone"] : ["name", "email", "phone"];
    const inputs = new Map(keys.map(key => [key, contactInput(form, key, greenhouse)]));
    // Require both standard anchors, not a single email box that could belong to a different task.
    if (!inputs.get(keys[0]) || !inputs.get("email")) return null;
    const blanks = new Map([...inputs].filter(([, input]) => input && available(input)));
    return { form, blanks };
  }

  chrome.runtime.onConnect.addListener(port => {
    if (port.name !== "ghostless-contact-review") return;
    if (port.sender?.id !== chrome.runtime.id || port.sender.url !== chrome.runtime.getURL("popup.html") ||
        window !== window.top || document.visibilityState !== "visible") {
      port.disconnect();
      return;
    }
    const href = location.href;
    const job = globalThis.GhostlessAts.parseAtsUrl(href);
    const review = job?.canFill && scan(job.ats);
    if (!review || !review.blanks.size) {
      port.postMessage({ type: "UNSUPPORTED" });
      return;
    }

    const { form, blanks } = review;
    const events = new AbortController();
    const options = { signal: events.signal, capture: true };
    const observer = new MutationObserver(stale);
    let open = true;
    let started = false;
    let ownInput;

    function finish(message) {
      if (!open) return;
      open = false;
      events.abort();
      observer.disconnect();
      if (message) port.postMessage(message);
    }

    function stale() {
      finish({ type: "STALE", started });
    }

    function unchanged() {
      if (!open || document.visibilityState !== "visible" || location.href !== href || !form.isConnected ||
          observer.takeRecords().length) return false;
      const now = scan(job.ats);
      return now?.form === form && now.blanks.size === blanks.size &&
        [...blanks].every(([key, input]) => now.blanks.get(key) === input);
    }

    observer.observe(form, { attributes: true, childList: true, characterData: true, subtree: true });
    observer.observe(form.parentElement, { childList: true });
    form.addEventListener("input", event => { if (event !== ownInput) stale(); }, options);
    form.addEventListener("change", stale, options);
    form.addEventListener("reset", stale, options);
    form.addEventListener("submit", event => {
      if (ownInput) event.preventDefault();
      stale();
    }, options);
    document.addEventListener("visibilitychange", stale, options);
    window.addEventListener("pagehide", stale, options);
    window.addEventListener("popstate", stale, options);
    window.addEventListener("hashchange", stale, options);
    window.navigation?.addEventListener("currententrychange", stale, options);
    port.onDisconnect.addListener(() => finish());
    port.onMessage.addListener(message => {
      if (!open) return;
      const values = message?.values;
      if (message?.type !== "FILL_APPROVED" || !values || typeof values !== "object" || Array.isArray(values)) {
        return stale();
      }
      const entries = Object.entries(values);
      if (!entries.length || !unchanged()) return stale();
      for (const [key, value] of entries) {
        const input = blanks.get(key);
        if (!input || typeof value !== "string" || !value.trim() || value.length > 254 ||
            /[\x00-\x1f\x7f]/.test(value) || (input.maxLength >= 0 && value.length > input.maxLength)) {
          return stale();
        }
      }

      // A later input handler can silently overwrite an earlier field without a DOM mutation.
      const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      const filled = new Map();
      for (const [key, value] of entries) {
        if (!unchanged()) return stale();
        const input = blanks.get(key);
        blanks.delete(key);
        started = true;
        setValue.call(input, value);
        filled.set(input, value);
        ownInput = new Event("input", { bubbles: true });
        input.dispatchEvent(ownInput);
        ownInput = null;
        for (const [field, expected] of filled) {
          if (!field.isConnected || field.value !== expected) return stale();
        }
      }
      if (!unchanged()) return stale();
      finish({ type: "FILLED", count: entries.length });
    });
    port.postMessage({ type: "FIELDS", url: job.canonical_url, keys: [...blanks.keys()] });
  });
})();
