"use strict";

/**
 * The mlq queues, and the list that shows and controls them. The dashboard's
 * overview and the queue page draw the same one; the sidebar has rows of its
 * own but takes its words and actions from here.
 *
 * A page that loads this sets the hooks below and calls `absorbQueues` with
 * each state frame.
 */

/** Every machine's mlq queue: {machine, label, snapshot, base}, this machine's first. */
let queues = [];
/** Key of the job whose cancel waits to be confirmed, with the state it was asked in. */
let confirming = null;
let confirmingSince = 0;
/** Requests on their way: "<machine>/<job>/<action>". Their buttons wait. */
const sending = new Set();

/** Draw the page again; called when a list changes without a state frame. */
let redrawJobs = () => {};
/** The dashboard board a job writes to, if the page has boards; and opening it. */
let boardOfJob = () => null;
let openBoardOf = () => {};

const LOST_CONTACT = "needs_attention";
const LOST_HINT = "It may still be running. `mlq recover` on that machine settles it.";
/** A second tap this soon is the end of a double tap, not an answer. */
const SETTLE_MS = 400;

/* ---------------------------------------------------------------- machines */

const localLabel = () => "This machine";
/** Where a machine's own API is reached from here. */
const apiBase = (remote) => (remote ? `/api/remotes/${encodeURIComponent(remote)}` : "");

const REMOTE_PROBLEM = {
  unreachable: "Unreachable",
  auth: "SSH login refused",
  host_key: "Host key not trusted",
  missing: "TensorWatch not installed",
  too_old: "TensorWatch too old",
  failed: "Connection failed",
};

const JOB_LISTS = ["attention", "running", "queued", "recent"];

/** A machine's mlq snapshot with its jobs named the way this page names boards. */
function machineQueue(snapshot, remote) {
  const named = (board) => `${board}@${remote}`;
  const own = (job) => ({ ...job, key: String(job.id), remote: null });
  const theirs = (job) => ({
    ...job, key: `${job.id}@${remote}`, remote,
    board: job.board ? named(job.board) : job.board, boards: (job.boards || []).map(named),
  });
  // An older TensorWatch over there sends only running and queued jobs.
  const lists = JOB_LISTS.map((list) => [list, (snapshot[list] || []).map(remote ? theirs : own)]);
  return { ...snapshot, ...Object.fromEntries(lists) };
}

function absorbQueues(payload) {
  if (payload.now) syncClock(payload.now);
  queues = payload.queue ? [{ machine: "", label: localLabel(), snapshot: machineQueue(payload.queue, null), base: "" }] : [];
  for (const link of payload.remotes || []) {
    if (!link.queue) continue;
    const snapshot = machineQueue(link.queue, link.name);
    // A link that is down cannot carry an action: its queue reads as offline.
    queues.push({
      machine: link.name, label: link.label, base: apiBase(link.name),
      snapshot: link.state === "connected" ? snapshot
        : { ...snapshot, connected: false, error: `${link.label} is not connected.` },
    });
  }
}

const allJobs = () => queues.flatMap(({ snapshot }) => [...snapshot.attention, ...snapshot.running, ...snapshot.queued]);
const jobByKey = (key) => allJobs().find((job) => job.key === key) || null;
const queueOf = (job) => queues.find((group) => group.machine === (job.remote || "")) || null;
/** Several machines' queues, or another machine's alone, are labelled by machine. */
const queuesGrouped = () => queues.length > 1 || Boolean(queues[0]?.machine);

/** What the lists show, without the readings that `patchJobs` keeps current. */
const queuesKey = () => queues.map(({ machine, label, snapshot }) => [machine, label, {
  ...snapshot, updated_at: undefined,
  running: snapshot.running.map((job) => ({ ...job, cpu: undefined, vram: undefined, memory: undefined })),
}]);

/* ------------------------------------------------------------------- words */

const isActive = (job) => job.state === "running" || job.state === "starting";
const triesOf = (job) => Number.parseInt(job.attempts, 10) || 0;
/** What a waiting job waits for. An older TensorWatch sends only mlqd's code. */
const waitText = (job) => job.wait || (job.reason || job.state).split(":")[0].replaceAll("_", " ");

const usageText = (job) => [
  Number.isFinite(job.cpu) ? `${Math.round(job.cpu)}% CPU` : "",
  job.vram ? `${fmtBytes(job.vram)} VRAM` : "",
].filter(Boolean).join(" · ");

const STATE_WORD = { succeeded: "Done", failed: "Failed", cancelled: "Cancelled", lost: "Lost", skipped: "Skipped" };
const STATE_TONE = { succeeded: "ok", failed: "bad", lost: "bad" };

const queueWord = (snapshot) =>
  !snapshot.connected ? "offline" : snapshot.paused ? "paused" : snapshot.admission_blocked ? "admission blocked"
    : `${snapshot.queued.length} waiting`;
const queueTone = (snapshot) =>
  (!snapshot.connected ? " bad" : snapshot.paused || snapshot.admission_blocked ? " warn" : "");

function queueSummary(snapshot) {
  if (!snapshot.connected) return "mlq offline · last known state";
  const limit = snapshot.effective_limit;
  const held = snapshot.queued.filter((job) => job.state === "held").length;
  return [`${snapshot.active_leases}${limit ? ` of ${limit}` : ""} running`,
    `${snapshot.queued.length - held} waiting`, held ? `${held} held` : "",
    snapshot.admission_blocked && !snapshot.paused ? "admission blocked" : ""].filter(Boolean).join(" · ");
}

function slotBar(snapshot) {
  const limit = snapshot.effective_limit;
  return snapshot.connected && limit
    ? h("span", { class: "slots", title: `${snapshot.active_leases} of ${limit} slots in use` },
      ...Array.from({ length: Math.min(limit, 8) }, (_, i) => h("i", { class: i < snapshot.active_leases ? "on" : null })))
    : null;
}

/* ----------------------------------------------------------------- actions */

/** Whether the machine's TensorWatch can pause, release and retry: older ones only cancel. */
const managed = (snapshot) => snapshot.connected && snapshot.paused !== undefined;
const canPause = managed;
const canCancel = (job, snapshot) => snapshot.connected && !job.cancelling;

const sendingKey = (group, action, job) => `${group.machine}/${job ? job.id : ""}/${action}`;

const DONE = {
  cancel: (job) => (isActive(job) ? `Stopping ${job.name}. Its slot frees up once it exits.` : `Cancelled ${job.name}`),
  release: (job) => `Released ${job.name}`,
  retry: (job) => `Queued ${job.name} again`,
  pause: () => "Paused the queue",
  unpause: () => "Resumed the queue",
};

/** Ask a machine's mlq to act on a job, or on the whole queue when there is no `job`. */
function queueAct(group, action, job = null) {
  const key = sendingKey(group, action, job);
  if (sending.has(key)) return Promise.resolve();
  sending.add(key);
  redrawJobs();
  // A cancel says what it was asked about: ending a run is not what someone
  // agreed to who saw the job waiting.
  return post(`${group.base}/api/queue/${job ? `${job.id}/` : ""}${action}`, action === "cancel" ? { state: job.state } : undefined)
    .then(() => say(DONE[action](job)), reportError)
    .finally(() => {
      sending.delete(key);
      redrawJobs();
    });
}

function togglePaused(machine) {
  const group = queues.find((item) => item.machine === machine);
  if (group && canPause(group.snapshot)) queueAct(group, group.snapshot.paused ? "unpause" : "pause");
}

const confirmKey = (job) => `${job.key}/${job.state}`;

function askCancel(job) {
  confirming = confirmKey(job);
  confirmingSince = Date.now();
  redrawJobs();
}

function answerCancel(group, job, yes) {
  if (yes && Date.now() - confirmingSince < SETTLE_MS) return;
  confirming = null;
  if (yes) queueAct(group, "cancel", job);
  redrawJobs();
}

/* -------------------------------------------------------------------- list */

/** A section's title row: the machine or "Queue", what it is doing, and pausing it. */
function queueHeading(group, title) {
  const { snapshot } = group;
  const verb = snapshot.paused ? "unpause" : "pause";
  return h("div", { class: "jq-head" },
    h("h3", { text: title }),
    h("span", { class: `note${queueTone(snapshot)}` }, slotBar(snapshot), queueSummary(snapshot)),
    canPause(snapshot)
      ? h("button", { type: "button", class: `btn sm${snapshot.paused ? " primary" : ""}`, dataset: { act: `pause:${group.machine}` },
        disabled: sending.has(sendingKey(group, verb, null)), onclick: () => togglePaused(group.machine) },
      icon(snapshot.paused ? "play" : "pause"), snapshot.paused ? "Resume" : "Pause")
      : null);
}

function jobList(group) {
  const { snapshot } = group;
  const held = snapshot.queued.filter((job) => job.state === "held");
  const waiting = snapshot.queued.filter((job) => job.state !== "held");
  const section = (title, jobs, row) => (jobs.length
    ? [h("h4", {}, title, h("span", { text: String(jobs.length) })),
      h("ul", { class: "jl" }, ...jobs.map((job) => row(group, job)))]
    : []);
  const live = JOB_LISTS.slice(0, 3).some((list) => snapshot[list].length);
  return h("div", { class: "jq" },
    snapshot.connected ? null : h("div", { class: "msg" }, icon("alert"), h("div", {},
      h("b", { text: queuesGrouped() ? `${group.label}: mlq isn't responding.` : "mlq isn't responding." }),
      " This is the last known state, and jobs can't be changed until it's back.",
      h("span", { class: "src", text: (snapshot.error || "").replace(/\s+/g, " ") }))),
    snapshot.connected && snapshot.paused
      ? h("div", { class: "msg warn" }, icon("pause"), h("div", {}, h("b", { text: "The queue is paused." }),
        " Running jobs carry on; nothing new starts until you resume it."))
      : null,
    live ? null : h("p", { class: "jq-empty", text: "Nothing running or waiting." }),
    ...section("Lost contact", snapshot.attention, activeRow),
    ...section("Running", snapshot.running, activeRow),
    ...section("Up next", waiting, waitingRow),
    ...section("Held", held, waitingRow),
    ...section("Recent", snapshot.recent, recentRow));
}

/** One job: its name, a line of details, its buttons, and below them a question or a meter. */
function jobItem(group, job, { tone = "", details = [], actions = [], meter = null }) {
  const asking = confirming === confirmKey(job) && canCancel(job, group.snapshot);
  const board = boardOfJob(job);
  const parts = [...details,
    board
      ? h("button", { type: "button", class: "boardlink", text: board.short, title: "Open its board",
        dataset: { act: `open:${job.key}` }, onclick: () => openBoardOf(job) })
      : job.project,
    `#${job.id}`].filter(Boolean);
  return h("li", { class: `jr ${tone}`, dataset: { job: job.key } },
    h("div", { class: "jr-main" },
      h("div", { class: "jr-name", title: job.name, text: job.name }),
      h("div", { class: "jr-meta" }, ...parts.map((part) => (part.tagName === "SPAN" ? part : h("span", {}, part))))),
    asking || !actions.length ? null : h("div", { class: "jr-acts" }, ...actions),
    asking ? cancelQuestion(group, job) : null,
    meter);
}

function actionButton(group, job, action, label, iconName, onclick) {
  return h("button", { type: "button", class: "btn sm", dataset: { act: `${action}:${job.key}` },
    "aria-label": `${label} ${job.name}`, disabled: sending.has(sendingKey(group, action, job)), onclick },
  icon(iconName), label);
}

const cancelButton = (group, job) => (canCancel(job, group.snapshot)
  ? [actionButton(group, job, "cancel", isActive(job) ? "Stop" : "Cancel", isActive(job) ? "stop" : "close", () => askCancel(job))]
  : []);

/** Cancelling is one slip away from losing a day of training, so say what it costs. */
function cancelQuestion(group, job) {
  const active = isActive(job);
  const cost = active ? (job.since ? ["This ends the run ", since(job.since, true), " in."] : ["This ends the run."])
    : job.state === LOST_CONTACT ? ["mlq lost contact with it, so the command may still be running."]
      : ["This takes it out of the queue."];
  // "Keep" takes over the focus of the button that asked (see `rebuild`), so a
  // held Enter answers no.
  return h("div", { class: "jr-ask", role: "group", "aria-label": `${active ? "Stop" : "Cancel"} ${job.name}?` },
    h("p", {}, h("b", { text: active ? "Stop it?" : "Cancel it?" }), " ", ...cost),
    h("button", { type: "button", class: "btn sm confirm", dataset: { act: `confirm:${job.key}` },
      onclick: () => answerCancel(group, job, true) }, active ? "Stop run" : "Cancel job"),
    h("button", { type: "button", class: "btn sm", dataset: { act: `cancel:${job.key}` },
      onclick: () => answerCancel(group, job, false) }, "Keep"));
}

const priorityText = (job) => (job.priority ? `priority ${job.priority}` : "");

function activeRow(group, job) {
  const lost = job.state === LOST_CONTACT;
  const timed = !lost && job.time_limit && job.since;
  const fraction = timed ? Math.min(1, (nowSec() - job.since) / job.time_limit) : 0;
  const elapsed = job.since ? since(job.since, true) : null;
  return jobItem(group, job, {
    tone: lost ? "lost" : "active",
    details: lost ? [LOST_HINT] : [
      job.cancelling ? "stopping…" : job.state === "starting" ? "starting…" : "",
      elapsed && (timed ? h("span", {}, elapsed, ` of ${dur(job.time_limit, true)}`) : elapsed),
      triesOf(job) > 1 ? `attempt ${job.attempts}` : "",
      priorityText(job),
      h("span", { class: "jr-use", dataset: { use: job.key }, text: usageText(job) }),
    ],
    actions: cancelButton(group, job),
    meter: timed ? h("div", { class: "jr-meter" }, h("i", { class: fraction >= NEAR_LIMIT ? "near" : null,
      dataset: { limitFrom: job.since, limitSpan: job.time_limit }, style: `width:${(fraction * 100).toFixed(0)}%` })) : null,
  });
}

function waitingRow(group, job) {
  const held = job.state === "held";
  return jobItem(group, job, {
    details: [
      // Under "Held" the word would repeat on every row.
      job.cancelling ? "cancelling…" : held ? "" : waitText(job),
      priorityText(job),
      job.queued_at ? h("span", {}, "added ", since(job.queued_at), " ago") : "",
      job.time_limit ? `limit ${dur(job.time_limit, true)}` : "",
    ],
    actions: [
      ...(held && managed(group.snapshot) && !job.cancelling
        ? [actionButton(group, job, "release", "Release", "play", () => queueAct(group, "release", job))] : []),
      ...cancelButton(group, job),
    ],
  });
}

function recentRow(group, job) {
  return jobItem(group, job, {
    tone: "past",
    details: [
      h("span", { class: STATE_TONE[job.state] || null, text: STATE_WORD[job.state] || job.state }),
      job.outcome,
      job.finished_at ? h("span", {}, since(job.finished_at), " ago") : "",
    ],
    actions: managed(group.snapshot) && (job.state === "failed" || job.state === "lost")
      ? [actionButton(group, job, "retry", "Retry", "restart", () => queueAct(group, "retry", job))] : [],
  });
}

/** Keep the running jobs' readings current without building the list again. */
function patchJobs(container) {
  for (const el of container.querySelectorAll("[data-use]")) {
    const job = jobByKey(el.dataset.use);
    const text = job ? usageText(job) : "";
    if (el.textContent !== text) el.textContent = text;
  }
}
