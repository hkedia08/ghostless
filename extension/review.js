import { findSaved, readSaved } from "./saved.js";

const fields = {
  first_name: ["First name", "text", 80],
  last_name: ["Last name", "text", 80],
  name: ["Full name", "text", 160],
  email: ["Email", "email", 254],
  phone: ["Phone", "tel", 32],
};
const title = document.getElementById("contactTitle");
const target = document.getElementById("contactTarget");
const step = document.getElementById("contactStep");
const list = document.getElementById("contactFields");
const reviewBtn = document.getElementById("reviewFields");
const editBtn = document.getElementById("editFields");
const fillBtn = document.getElementById("fillFields");
const changed = "The tab or form changed. Check the page and start a new review.";
const unavailable = "No supported blank contact fields in view. Scroll to the application and reopen, or fill manually.";
let current = null;

export function stopReview() {
  const previous = current;
  current = null;
  if (previous) {
    previous.rows = previous.choices = null;
    previous.port?.disconnect();
  }
  list.replaceChildren();
  editBtn.hidden = reviewBtn.hidden = fillBtn.hidden = true;
  fillBtn.disabled = true;
}

function finish(message) {
  stopReview();
  title.textContent = "Contact fill";
  step.textContent = message;
  document.getElementById("backBtn").textContent = "Back";
  title.focus();
}

function showInputs() {
  title.textContent = "Enter contact details";
  step.textContent = "Only visible, empty fields are shown. Leave a field blank to skip it.";
  current.choices = [];
  list.replaceChildren(...current.rows.map(row => row.label));
  editBtn.hidden = fillBtn.hidden = true;
  reviewBtn.hidden = false;
  current.rows[0].input.focus();
}

function entry(key) {
  const [name, type, limit] = fields[key];
  const label = document.createElement("label");
  label.textContent = name;
  const input = document.createElement("input");
  input.type = type;
  input.maxLength = limit;
  input.autocomplete = "off";
  input.spellcheck = false;
  const row = { key, label, input, entered: "" };
  input.addEventListener("input", event => {
    row.entered = event.isTrusted ? input.value : "";
  });
  label.append(input);
  return row;
}

reviewBtn.addEventListener("click", event => {
  if (!event.isTrusted || !current?.rows || reviewBtn.hidden) return;
  const choices = [];
  for (const { key, input, entered } of current.rows) {
    const value = input.value.trim();
    if (!value) continue;
    if (entered !== input.value || input.matches(":autofill") || !input.checkValidity() || value.length > input.maxLength ||
        (key === "phone" && !/^\+?[0-9][0-9 ().-]{3,31}$/.test(value)) || /[\x00-\x1f\x7f]/.test(value)) {
      step.textContent = `Enter a valid ${fields[key][0].toLowerCase()} or leave it blank.`;
      input.focus();
      return;
    }
    const label = document.createElement("label");
    label.className = "approval";
    const box = document.createElement("input");
    box.type = "checkbox";
    const text = document.createElement("span");
    text.textContent = `${fields[key][0]}: ${value}`;
    label.append(box, text);
    choices.push({ key, value, box, label });
    box.addEventListener("change", () => {
      fillBtn.disabled = !choices.some(choice => choice.box.checked);
    });
  }
  if (!choices.length) {
    step.textContent = "Enter at least one value to review.";
    current.rows[0].input.focus();
    return;
  }
  current.choices = choices;
  title.textContent = "Approve contact fields";
  step.textContent = "Select the exact values to share with this application.";
  list.replaceChildren(...choices.map(choice => choice.label));
  reviewBtn.hidden = fillBtn.disabled = true;
  editBtn.hidden = fillBtn.hidden = false;
  choices[0].box.focus();
});

editBtn.addEventListener("click", showInputs);

async function checkTab(review) {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const { tabId, windowId, href } = review.active;
  return current === review && !document.hidden && tab?.active && !tab.discarded && !tab.pendingUrl &&
    tab.id === tabId && tab.windowId === windowId && tab.status === "complete" && tab.url === href;
}

fillBtn.addEventListener("click", async event => {
  const review = current;
  if (!event.isTrusted || !review || fillBtn.disabled || fillBtn.hidden) return;
  const approved = review.choices.filter(choice => choice.box.checked);
  if (!approved.length) return;
  fillBtn.hidden = editBtn.hidden = true;
  list.replaceChildren();
  step.textContent = "Checking this tab and form again…";
  try {
    const saved = findSaved(await readSaved(), review.active.listing.canonical_url);
    if (current !== review) return;
    if (saved?.applied) return finish("Already marked applied here. Contact fill is off.");
    if (!await checkTab(review)) {
      if (current === review) finish(changed);
      return;
    }
    review.count = approved.length;
    review.port.postMessage({
      type: "FILL_APPROVED",
      values: Object.fromEntries(approved.map(({ key, value }) => [key, value])),
    });
  } catch {
    if (current === review) finish("Could not verify this review. Check the form and reopen the popup.");
  }
});

export async function startReview(active) {
  stopReview();
  const review = { active };
  current = review;
  title.textContent = "Review contact fill";
  target.textContent = active.href.split(/[?#]/, 1)[0];
  step.textContent = "Looking for supported blank fields…";
  try {
    if (!await checkTab(review)) {
      if (current === review) finish(changed);
      return;
    }
    // A port cannot silently retarget a newly loaded document at the same URL.
    const port = chrome.tabs.connect(active.tabId, { frameId: 0, name: "ghostless-contact-review" });
    review.port = port;
    port.onDisconnect.addListener(() => {
      const missing = chrome.runtime.lastError;
      if (current === review) finish(missing ? unavailable : "Contact review disconnected. Check the page and reopen the popup.");
    });
    port.onMessage.addListener(message => {
      if (current !== review) return;
      if (message?.type === "UNSUPPORTED") return finish(unavailable);
      if (message?.type === "STALE" && message.started) {
        return finish("The form changed during fill. Some approved values may be present. Check the page before retrying.");
      }
      if (message?.type === "FILLED" && review.count && message.count === review.count) {
        const noun = review.count === 1 ? "field" : "fields";
        return finish(`Filled ${review.count} approved ${noun}. Check the application. Nothing was submitted.`);
      }
      const keys = message?.keys;
      if (message?.type !== "FIELDS" || review.rows || message.url !== active.listing.canonical_url ||
          !Array.isArray(keys) || !keys.length || keys.length !== new Set(keys).size ||
          !keys.every(key => Object.hasOwn(fields, key))) return finish(changed);
      review.rows = keys.map(entry);
      showInputs();
    });
  } catch {
    if (current === review) finish(unavailable);
  }
}

chrome.tabs.onActivated.addListener(() => { if (current) finish(changed); });
chrome.tabs.onUpdated.addListener((id, change) => {
  if (current?.active.tabId === id && (change.url !== undefined || change.status === "loading")) finish(changed);
});
window.addEventListener("pagehide", stopReview);
