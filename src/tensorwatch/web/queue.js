"use strict";

/**
 * The queue in a page of its own: every machine's jobs and their controls, and
 * no boards. It is what `tensorwatch share` publishes, so it has to do well on
 * a phone: the stream is closed while the page is hidden and opened anew when
 * it returns, since a phone that slept keeps a dead one without noticing.
 */

const RETRY_MS = 5000;

let payload = null;
let stream = null;
let retry = null;
/** Why there is no live stream, in words; empty while there is one. */
let trouble = "";
let drawn = "";

/**
 * Whether the list is current. Until a frame says so its buttons are dead: a job
 * shown as waiting may have started while the phone was in a pocket.
 */
function setLive(live) {
  $("queues").inert = !live;
}

/** Draw soon, once, however much changed. */
let pending = false;
function schedule() {
  if (pending || document.hidden) return;
  pending = true;
  requestAnimationFrame(() => {
    pending = false;
    render();
  });
}
redrawJobs = schedule;

/** Another machine whose queue is not here, and why. */
function machineNote(link) {
  const failed = link.state === "error";
  const why = failed ? `${REMOTE_PROBLEM[link.error?.kind] || "Not connected"}.`
    : link.state === "connected" ? "No mlq queue on this machine." : "Connecting…";
  return h("section", { class: "machine-off" }, h("h3", { text: link.label }), h("p", { class: failed ? "bad" : null, text: why }));
}

function render() {
  const banner = trouble ? h("div", { class: "msg warn" }, icon("alert"), h("div", { text: trouble })) : "";
  if ($("connection").dataset.text !== trouble) {
    $("connection").dataset.text = trouble;
    $("connection").replaceChildren(...[banner].filter(Boolean));
  }
  if (!payload) return;
  const missing = (payload.remotes || []).filter((link) => link.enabled && !link.queue);
  const key = JSON.stringify([queuesKey(), missing, confirming, [...sending]]);
  if (key === drawn) {
    patchJobs($("queues"));
    return;
  }
  drawn = key;
  const waiting = allJobs().filter((job) => !isActive(job)).length;
  document.title = `${allJobs().length - waiting} running, ${waiting} waiting · Queue`;
  rebuild($("queues"), h("div", {},
    ...queues.map((group) => h("section", {}, queueHeading(group, group.label), jobList(group))),
    ...missing.map(machineNote),
    queues.length || missing.length ? null : h("p", { class: "muted", text: "The mlq queue is turned off in TensorWatch's registry." })));
}

function absorb(fresh) {
  payload = fresh;
  absorbQueues(fresh);
  // "This machine" would be the phone in the reader's hand.
  for (const group of queues) if (!group.machine) group.label = fresh.server.hostname;
  trouble = "";
  setLive(true);
  schedule();
}

/** A stream that will not come back by itself: ask why, and try again shortly. */
async function explain() {
  let message = "Not connected. Trying again…";
  try {
    await request("GET", "/api/queue");
  } catch (error) {
    if (error.status === 403) message = error.message;
  }
  if (stream?.readyState === EventSource.OPEN) return;  // it came back meanwhile
  trouble = message;
  schedule();
}

function connect() {
  disconnect();
  const mine = stream = new EventSource("/api/queue/events");
  mine.onmessage = (event) => absorb(JSON.parse(event.data));
  mine.onerror = () => {
    if (stream !== mine) return;
    setLive(false);
    explain();
    // The browser retries a dropped connection, but not one that was refused.
    if (mine.readyState === EventSource.CLOSED) retry = setTimeout(connect, RETRY_MS);
  };
}

function disconnect() {
  clearTimeout(retry);
  stream?.close();
  stream = null;
  setLive(false);
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    confirming = null;
    disconnect();
  } else {
    pending = false;  // a frame asked for while hidden may never have run
    connect();
  }
});
window.addEventListener("pagehide", disconnect);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) connect();
});
window.addEventListener("online", () => {
  if (!document.hidden) connect();
});

if (!document.hidden) connect();
setInterval(() => {
  if (!document.hidden) tick();
}, 1000);
