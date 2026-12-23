"use strict";

/**
 * What the dashboard and the queue page share: formatting, elements, icons,
 * requests and toasts. Loaded before them as a classic script, whose top-level
 * names the later ones see.
 */

const $ = (id) => document.getElementById(id);

/* --------------------------------------------------------------- formatting */

/** How far this device's clock is behind the manager's, in seconds. */
let clockSkew = 0;
/** The time by the manager's clock, which every timestamp here was taken by. */
const nowSec = () => Date.now() / 1000 + clockSkew;
/** Read the manager's clock off a state frame; small differences are the trip here. */
function syncClock(now) {
  const skew = now - Date.now() / 1000;
  if (Math.abs(skew - clockSkew) > 2) clockSkew = Math.abs(skew) > 2 ? skew : 0;
}
const capital = (text) => (text ? text[0].toUpperCase() + text.slice(1) : "");

function fmtBytes(n) {
  if (!n) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = n;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value < 10 && unit > 0 ? value.toFixed(1) : Math.round(value)} ${units[unit]}`;
}

/** A duration in the largest unit that reads naturally ("8s", "3 min", "2 h 5 min", "4 days"). */
function dur(secs, long = false) {
  const s = Math.max(0, secs);
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 172800) {
    const hours = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    return long && mins ? `${hours} h ${mins} min` : `${hours} h`;
  }
  return `${Math.floor(s / 86400)} days`;
}

const fmtAge = (since) => (since ? dur(nowSec() - since) : "–");

/* ---------------------------------------------------------------------- dom */

/** Build an element: h("button", {class: "btn", onclick}, "text", child). */
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "title") el.title = value;
    else if (key === "hidden") el.hidden = true;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false || child === "") continue;
    el.append(typeof child === "object" ? child : document.createTextNode(String(child)));
  }
  return el;
}

const code = (text) => h("code", { text });
const kbd = (text) => h("kbd", { text });

/** Elapsed time since `t`, kept current by `tick()` without a render. */
const since = (t, long = false) =>
  h("span", { dataset: long ? { since: t, long: "1" } : { since: t }, text: dur(nowSec() - t, long) });
/** Time left until `t`; a retry that is due reads "a moment" until the next state frame. */
const untilText = (secs) => (secs > 0.5 ? dur(secs) : "a moment");
const until = (t) => h("span", { dataset: { until: t }, text: untilText(t - nowSec()) });
/** Elapsed time with no timestamp to count from. */
const sinceOrDash = (t, long = false) => (t ? since(t, long) : h("span", { text: "–" }));

/** Past this share of its time limit, a run's meter warns. */
const NEAR_LIMIT = 0.8;

function tick() {
  if (typeof document.querySelectorAll !== "function") return;
  const t = nowSec();
  for (const el of document.querySelectorAll("[data-since]")) {
    el.textContent = dur(t - Number(el.dataset.since), Boolean(el.dataset.long));
  }
  for (const el of document.querySelectorAll("[data-until]")) {
    el.textContent = untilText(Number(el.dataset.until) - t);
  }
  for (const el of document.querySelectorAll("[data-limit-from]")) {
    const fraction = Math.min(1, (t - Number(el.dataset.limitFrom)) / Number(el.dataset.limitSpan));
    el.style.width = `${(fraction * 100).toFixed(0)}%`;
    el.classList.toggle("near", fraction >= NEAR_LIMIT);
  }
}

/**
 * Replace a container's content and put focus and scroll back where they were,
 * so a state update never yanks the keyboard or the page out from under you.
 */
function rebuild(container, content) {
  const focused = document.activeElement;
  let focusSelector = null;
  if (focused && container.contains?.(focused)) {
    for (const attr of ["data-act", "data-menu", "data-job", "data-board"]) {
      const host = focused.closest?.(`[${attr}]`);
      if (host) {
        focusSelector = `[${attr}="${CSS.escape(host.getAttribute(attr))}"]`;
        break;
      }
    }
  }
  const scroll = container.scrollTop;
  container.replaceChildren(content);
  container.scrollTop = scroll;
  if (focusSelector) container.querySelector?.(focusSelector)?.focus();
}

/* --------------------------------------------------------------------- api */

async function request(method, path, body) {
  const response = await fetch(path, {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    // A proxy's error page has neither: HTTP/2 dropped the status text.
    throw Object.assign(new Error(detail.error || response.statusText || `HTTP ${response.status}`),
      { status: response.status });
  }
  return response.json();
}

const post = (path, body) => request("POST", path, body);
/* ------------------------------------------------------------------- icons */

// 24px grid, drawn as strokes so they take the text colour and stay crisp small.
const ICONS = {
  play: "M8 5.5v13l10.5-6.5z",
  stop: "M7 7h10v10H7z",
  pause: "M9 6v12M15 6v12",
  circle: "M12 6.5a5.5 5.5 0 1 0 0 11 5.5 5.5 0 0 0 0-11z",
  restart: "M19.5 12a7.5 7.5 0 1 1-2.2-5.3M19.5 4.5v4.6h-4.6",
  refresh: "M4.5 12a7.5 7.5 0 0 1 12.8-5.3L19.5 9M19.5 4.5V9H15M19.5 12a7.5 7.5 0 0 1-12.8 5.3L4.5 15M4.5 19.5V15H9",
  log: "M6 3.5h8.5l3.5 3.5v13.5H6zM9.5 11h5M9.5 14.5h5M9.5 18h3",
  external: "M13.5 5H19v5.5M19 5l-8 8M10 7H6v11h11v-4",
  trash: "M5 7.5h14M10 7.5V5h4v2.5M7 7.5l.9 11.5h8.2L17 7.5",
  plus: "M12 5.5v13M5.5 12h13",
  close: "M6.5 6.5l11 11M17.5 6.5l-11 11",
  home: "M3.5 10.5 12 3.5l8.5 7V20h-5.5v-6h-6v6H3.5z",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-3.5-3.5",
  command: "M9 6a3 3 0 1 0-3 3h12a3 3 0 1 0-3-3v12a3 3 0 1 0 3-3H6a3 3 0 1 0 3 3z",
  side: "M4 4.5h16v15H4zM9.5 4.5v15",
  wave: "M3 12h4l3-7 4 14 3-7h4",
  pane: "M3.5 5h17v14h-17zM3.5 9.5h17",
  moon: "M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z",
  sun: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4",
  more: "M5.5 12h.01M12 12h.01M18.5 12h.01",
  copy: "M8.5 8.5h11v11h-11zM15.5 8.5v-4h-11v11h4",
  alert: "M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17zM12 7.5v5.5M12 16.5v.01",
  bulb: "M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z",
  chev: "M6 9l6 6 6-6",
  check: "M5 12.5 9.5 17 19 7.5",
  queue: "M4 6h16M4 12h16M4 18h10",
};
const SVG_NS = "http://www.w3.org/2000/svg";

function icon(name) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", `icon i-${name}`);
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

/** Swap a button's icon only when it changes, so renders do not churn the DOM. */
function setIcon(button, name) {
  if (button.dataset.icon === name) return;
  button.dataset.icon = name;
  button.replaceChildren(icon(name));
}

function setLabel(button, label) {
  if (button.title === label) return;
  button.title = label;
  button.setAttribute("aria-label", label);
}

function iconButton(name, label, handler, className = "icon-btn") {
  const button = h("button", { type: "button", class: className, onclick: handler });
  setIcon(button, name);
  setLabel(button, label);
  return button;
}

function textButton(label, handler, className = "") {
  return h("button", { type: "button", class: className || null, onclick: handler, text: label });
}

/** A labelled status-page button, optionally with an icon and its shortcut. */
function button(label, handler, { iconName = null, primary = false, key = null, act = null } = {}) {
  // data-act lets a rebuilt page put the focus back on the same button.
  return h("button", { type: "button", class: `btn${primary ? " primary" : ""}`, onclick: handler,
    dataset: { act: act || (typeof label === "string" ? label : "") } },
    iconName && icon(iconName), label, key && kbd(key));
}

/* ------------------------------------------------------------------ toasts */

/**
 * A message that outlives the render that caused it, optionally with one action
 * (undo). Shown over the pane rather than in the sidebar: the sidebar's totals
 * line should not jump every time something is confirmed.
 */
function toast(text, { kind = "info", ttl = 5000, action = null } = {}) {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  if (kind === "error") el.setAttribute("role", "alert");
  const label = document.createElement("span");
  label.textContent = text;
  el.append(label);
  let timer = null;
  const dismiss = () => {
    clearTimeout(timer);
    el.remove();
  };
  if (action) {
    el.append(textButton(action.label, () => {
      dismiss();
      action.run();
    }));
  }
  el.append(iconButton("close", "Dismiss", dismiss));
  el.dataset.kept = action ? "1" : "";
  $("toasts").append(el);
  // Keep the stack short, but never drop a pending undo to do it.
  while ($("toasts").children.length > 4) {
    const oldest = [...$("toasts").children].find((item) => !item.dataset.kept);
    if (!oldest) break;
    oldest.remove();
  }
  timer = setTimeout(dismiss, ttl);
}

const say = (text, ttl = 4000) => toast(text, { ttl });

function reportError(err) {
  toast(err && err.message ? err.message : String(err), { kind: "error", ttl: 9000 });
}
