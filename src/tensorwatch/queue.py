"""mlq queue integration over the mlqd socket.

TensorWatch subscribes to `mlqd` directly - it opens the Unix socket, sends one
``subscribe`` op, and then reads pushed snapshots. There is no polling and no
`mlq` subprocess in the loop: the daemon sends a frame when, and only when, the
queue changes.

Mutations such as cancel use a separate request/response connection. They must
not share the subscription socket: any further bytes on that stream end it.

mlqd measures what each running job uses, but a quiet queue pushes nothing, so
those readings go stale. While someone is watching and a job runs, a second
thread asks for ``status`` every few seconds, which makes mlqd measure again.

Wire format (mlqueue/src/protocol.rs): big-endian u32 length prefix followed by
JSON. The reply payload of a subscription frame is the same ``status`` view that
``mlq status --json`` prints, so one parser serves both.
"""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import threading
import time
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import AbstractSet, Any, Callable, Mapping, Sequence

#: Must match ``PROTOCOL_VERSION`` in mlqueue/src/protocol.rs.
PROTOCOL_VERSION = 8
#: Mirrors the daemon's ``DEFAULT_MAX_FRAME_BYTES``; a bigger prefix is a desync.
MAX_FRAME_BYTES = 1 << 20
#: States mlq reports for work that occupies a slot.
ACTIVE_STATES = ("running", "starting")
#: mlqd lost the run's supervisor and cannot tell whether the command is still
#: alive. Its slot stays taken until ``mlq recover`` settles it.
LOST_CONTACT = "needs_attention"
#: States mlq reports for work that has not finished yet.
LIVE_STATES = (*ACTIVE_STATES, LOST_CONTACT, "queued", "held", "ready", "pending")
#: Finished jobs a snapshot keeps, newest first, and how far back it looks.
RECENT = 5
RECENT_WINDOW = 24 * 60 * 60.0
#: Seconds between usage readings while someone watches a running job.
USAGE_INTERVAL = 5.0
#: Another job's name inside a wait reason ("after sweep-lr1e4").
REF_NAME_LIMIT = 28
OUTCOME_LIMIT = 80
#: The lists of jobs a snapshot has.
JOB_LISTS = ("running", "queued", "attention", "recent")
#: What a viewer may ask mlqd to do to one job, and to the whole queue.
JOB_ACTIONS = ("cancel", "release", "retry")
QUEUE_ACTIONS = ("pause", "unpause")
RECONNECT_BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0)
#: A subscription that lasted this long was healthy: the next failure restarts the
#: backoff ladder instead of inheriting an old outage's delay.
STABLE_SESSION = 60.0
READ_TIMEOUT = 5.0
#: A frame that stops halfway means a half-open socket; reconnect instead of hanging.
MID_FRAME_TIMEOUT = 30.0
#: A job is attributed to a board when the board's logdir sits at most this many
#: levels below the job's working directory...
MAX_BOARD_DEPTH = 3
#: ...when falling back to the working directory, and then only if it leaves a
#: single candidate: a repo with several watched logdirs cannot say which is moving.


def socket_path() -> Path:
    """Resolve mlqd's socket exactly like mlqueue's ``Paths``."""
    override = os.environ.get("MLQUEUE_RUNTIME_DIR")
    if override:
        return Path(override) / "mlqd.sock"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "mlqueue" / "mlqd.sock"
    state = os.environ.get("MLQUEUE_STATE_DIR") or os.environ.get("XDG_STATE_HOME")
    base = Path(state) if state else Path.home() / ".local" / "state"
    if not os.environ.get("MLQUEUE_STATE_DIR"):
        base = base / "mlqueue"
    return base / "runtime" / "mlqd.sock"


@dataclass(frozen=True, slots=True)
class QueueJob:
    """One mlq job, reduced to what the sidebar shows."""

    id: int
    name: str
    state: str
    priority: int
    #: mlq's admission reason for a job that is not running ("protected_drain", ...).
    reason: str
    cwd: str
    project: str
    #: Boards watching this job's output, matched by logdir containment.
    boards: tuple[str, ...]
    #: The single board to open for this job, when it is unambiguous.
    board: str | None
    #: Epoch seconds of the last transition (start time for a running job).
    since: float | None
    queued_at: float | None
    time_limit: float | None
    attempts: str
    #: What a waiting job waits for, in words ("after sweep-lr1e4").
    wait: str = ""
    #: Where it stands: "next", "ready", "after" another job, or "held".
    standing: str = ""
    cancelling: bool = False
    #: What a running job uses, from mlqd: percent of one core, and bytes.
    cpu: float | None = None
    vram: int | None = None
    memory: int | None = None
    #: How a finished job ended, beyond its state ("exit code 1"), and when.
    outcome: str = ""
    finished_at: float | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def signature(self) -> tuple[Any, ...]:
        """What changed about a job, leaving out readings that always do."""
        return (self.id, self.state, self.priority, self.reason, self.wait, self.boards,
                self.time_limit, self.attempts, self.cancelling, self.finished_at)


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    """Everything the dashboard needs about the queue."""

    connected: bool = False
    error: str | None = None
    running: tuple[QueueJob, ...] = ()
    #: Waiting jobs in the order the scheduler will take them; held ones last.
    queued: tuple[QueueJob, ...] = ()
    #: Runs mlqd lost contact with.
    attention: tuple[QueueJob, ...] = ()
    #: The last few finished jobs, newest first.
    recent: tuple[QueueJob, ...] = ()
    active_leases: int = 0
    effective_limit: int | None = None
    #: Nothing new starts until someone resumes the queue.
    paused: bool = False
    admission_blocked: bool = False
    protected_job: int | None = None
    updated_at: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "error": self.error,
            "running": [job.to_json() for job in self.running],
            "queued": [job.to_json() for job in self.queued],
            "attention": [job.to_json() for job in self.attention],
            "recent": [job.to_json() for job in self.recent],
            "active_leases": self.active_leases,
            "effective_limit": self.effective_limit,
            "paused": self.paused,
            "admission_blocked": self.admission_blocked,
            "protected_job": self.protected_job,
            "updated_at": self.updated_at,
        }

    @property
    def signature(self) -> tuple[Any, ...]:
        """What a viewer must be told about (elapsed time is derived client-side)."""
        return (
            self.connected,
            self.error,
            self.active_leases,
            self.effective_limit,
            self.paused,
            self.admission_blocked,
            *(
                tuple(job.signature for job in jobs)
                for jobs in (self.running, self.queued, self.attention, self.recent)
            ),
        )


def _ms(value: Any) -> float | None:
    return value / 1000.0 if isinstance(value, (int, float)) and value else None


def _elide(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


#: What mlqd measured to be in a job's way (``Blocker`` in mlqueue's controller),
#: which it sends alone or after the scheduler's own reason.
_BLOCKERS = {
    "waiting_for_memory": "waiting for memory",
    "waiting_for_cpus": "waiting for CPUs",
    "waiting_for_vram": "waiting for VRAM",
    "needs_idle_queue": "waiting for an empty queue",
    "exceeds_host": "needs more than the machine has free",
    "pressure_backoff": "waiting for the machine to calm down",
    "ramp_limit": "waiting for newly started jobs to settle",
    "legacy_drain": "waiting for older jobs to finish",
}
#: The order waiting jobs are listed in: the one the scheduler drains for, then
#: what is ready, then what waits on another job. Nothing but a release starts a
#: held one.
_STANDINGS = ("next", "ready", "after", "held")


def _jobs_in(detail: str, names: Mapping[int, str]) -> list[str]:
    """The jobs mlqd numbers in ``job 12 (pri 10)`` or ``jobs [3, 4]``, by name.

    Named rather than numbered, because the reader sees them in the same list.
    """
    return [
        _elide(names[job], REF_NAME_LIMIT) if job in names else f"#{job}"
        for job in map(int, re.findall(r"[0-9]+", detail))
    ]


def _wait(raw: Mapping[str, Any], names: Mapping[int, str]) -> tuple[str, str]:
    """What a waiting job waits for, in words, and where that leaves it.

    From mlqd's eligibility code (``waiting_for_higher_priority: job 9190 (pri
    10)``). cosmicbar's mlq extension says it the same way.
    """
    code, _, detail = str(raw.get("eligibility") or raw.get("state") or "").partition(": ")
    # A priority after the job reads as a second one, so only a list has several.
    jobs = _jobs_in(detail, names)
    other = jobs[0] if jobs else "another job"
    blocker = next((words for name, words in _BLOCKERS.items() if name in (code, *re.findall(r"\w+", detail))), "")
    match code:
        case "protected_drain":
            return f"next, {blocker or 'when a slot frees'}", "next"
        case "supersedes_lower_priority":
            return f"next, ahead of {other}", "next"
        case "waiting_for_slot" | "waiting_for_higher_priority" | "queued":
            # Behind the job above it in the list; naming that one on every row
            # would repeat one fact all the way down.
            return "queued", "ready"
        case _ if blocker:
            # Room, not rank, is what it waits for, whatever else mlqd says.
            return blocker, "ready"
        case "backfill_window_open" | "backfill_eligible":
            return f"may fit in before {other}", "ready"
        case "waiting_for_retry_delay":
            return "retrying shortly", "ready"
        case "behind_backfill_cutoff" | "backfill_bypass_consumed":
            return f"after {other}", "after"
        case "waiting_for_dependencies":
            more = f" and {len(jobs) - 1} more" if len(jobs) > 1 else ""
            return (f"after {other}{more}" if jobs else "after its dependencies"), "after"
        case "held":
            return "held", "held"
        case _:
            # A code this build does not know still reads better than nothing.
            return code.replace("_", " "), "ready"


def _outcome(raw: Mapping[str, Any], names: Mapping[int, str]) -> str:
    """How a job ended, without what its state already says."""
    reason = str(raw.get("stateReason") or "")
    if reason in ("", "cancelled by request"):
        return ""
    if match := re.fullmatch(r"command exited with code (\S+)", reason):
        return f"exit code {match[1]}"
    if match := re.fullmatch(r"command terminated by signal (\S+)", reason):
        return f"signal {match[1]}"
    if match := re.fullmatch(r"time limit of ([0-9]+) ms exceeded", reason):
        minutes = round(int(match[1]) / 60_000)
        hours, minutes = divmod(minutes, 60)
        spent = " ".join(part for part in (
            f"{hours} h" if hours else "", f"{minutes} min" if minutes or not hours else "",
        ) if part)
        return f"hit its {spent} limit"
    if match := re.fullmatch(r"prerequisite jobs (\[.*\]) did not satisfy required outcomes", reason):
        return f"{' and '.join(_jobs_in(match[1], names)[:2]) or 'a dependency'} did not succeed"
    return _elide(reason.removeprefix("cancelled "), OUTCOME_LIMIT)


def _usage(view: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
    """Job id -> what mlqd last measured it using."""
    found: dict[int, dict[str, Any]] = {}
    for raw in (view.get("telemetry") or {}).get("jobs") or ():
        cpu = raw.get("cpuUsedMillis")
        found[int(raw.get("job") or 0)] = {
            "cpu": cpu / 10.0 if isinstance(cpu, (int, float)) else None,
            "vram": raw.get("vramUsed"),
            "memory": raw.get("resident"),
        }
    return found


def _boards_for(
    cwd: str,
    args: Sequence[str],
    board_dirs: Mapping[str, Path],
    writing: AbstractSet[str] = frozenset(),
) -> tuple[str, ...]:
    """Boards this job actually writes to.

    The command line is the strong signal: a run that passes ``--run-dir
    runs/vapo`` or ``--output samples/rl/runs/x`` names its own logdir, so only
    the board watching that path is marked.  A job's cwd is merely where ``mlq
    submit`` ran - a repository holding several watched logdirs (``tb_logs`` and
    ``pretraining/runs`` and ``postraining/runs``) says nothing about which one is
    moving - so cwd containment is used only when it leaves exactly one candidate.
    """
    if not cwd:
        return ()
    root = _resolved(Path(cwd))
    resolved = {name: _resolved(logdir) for name, logdir in board_dirs.items()}

    referenced = _referenced_paths(root, args)
    named = [
        name
        for name, logdir in resolved.items()
        if any(_touches(candidate, logdir) for candidate in referenced)
    ]
    if named:
        return tuple(named)

    inside = [
        name
        for name, logdir in resolved.items()
        if _within(logdir, root, MAX_BOARD_DEPTH)
    ]
    if len(inside) == 1:
        return tuple(inside)
    # Several candidates in one repository (a live logdir and an archive, say): the
    # one actually receiving data is the run's. Frameworks like CleanRL name their
    # run directory themselves, so this is the common case.
    live = [name for name in inside if name in writing]
    if len(live) == 1:
        return tuple(live)
    # Still ambiguous, or absurdly broad ($HOME): no board, rather than the first.
    return ()


def _referenced_paths(root: Path, args: Sequence[str]) -> list[Path]:
    """Path-looking arguments, resolved against the job's working directory."""
    found: list[Path] = []
    for token in args:
        value = token.split("=", 1)[1] if token.startswith("-") and "=" in token else token
        if value.startswith("-") or "/" not in value:
            continue
        candidate = Path(value)
        found.append(_resolved(candidate if candidate.is_absolute() else root / candidate))
    return found


def _touches(candidate: Path, logdir: Path) -> bool:
    """True when a referenced path is the logdir, inside it, or contains it."""
    try:
        return candidate == logdir or candidate.is_relative_to(logdir) or logdir.is_relative_to(candidate)
    except (ValueError, OSError):
        return False


def _within(logdir: Path, root: Path, max_depth: int) -> bool:
    try:
        if logdir != root and not logdir.is_relative_to(root):
            return False
    except (ValueError, OSError):
        return False
    return len(logdir.parts) - len(root.parts) <= max_depth


def _resolved(path: Path) -> Path:
    """Resolve symlinks so containment is not merely lexical."""
    try:
        return path.resolve()
    except OSError:
        return path


def parse(
    view: Mapping[str, Any],
    board_dirs: Mapping[str, Path],
    writing: AbstractSet[str] = frozenset(),
) -> QueueSnapshot:
    """Turn an mlq ``status`` view into a snapshot."""
    now = time.time()
    jobs = view.get("jobs") or ()
    names = {int(raw.get("id") or 0): str(raw.get("name") or "?") for raw in jobs}
    usage = _usage(view)
    running: list[QueueJob] = []
    queued: list[tuple[tuple[Any, ...], QueueJob]] = []
    attention: list[QueueJob] = []
    recent: list[QueueJob] = []
    for raw in jobs:
        state = str(raw.get("state") or "")
        finished = _ms(raw.get("finishedAt"))
        if state not in LIVE_STATES and (finished is None or now - finished > RECENT_WINDOW):
            continue
        cwd = str(raw.get("cwd") or "")
        attempt_count = raw.get("attemptCount")
        max_attempts = raw.get("maxAttempts")
        args = [str(token) for token in (raw.get("args") or ())]
        boards = _boards_for(cwd, args, board_dirs, writing)
        waiting = state in LIVE_STATES and state not in (*ACTIVE_STATES, LOST_CONTACT)
        wait, standing = _wait(raw, names) if waiting else ("", "")
        job = QueueJob(
            id=int(raw.get("id") or 0),
            name=str(raw.get("name") or "?"),
            state=state,
            priority=int(raw.get("priority") or 0),
            reason=str(raw.get("eligibility") or ""),
            cwd=cwd,
            project=Path(cwd).name if cwd else "",
            boards=boards,
            board=boards[0] if boards else None,
            # A job's other changes move updatedAt too; an older mlqd has no more.
            since=_ms(raw.get("startedAt")) or _ms(raw.get("updatedAt")),
            queued_at=_ms(raw.get("createdAt")),
            time_limit=(raw["timeLimitMs"] / 1000.0) if raw.get("timeLimitMs") else None,
            attempts=(
                f"{attempt_count}/{max_attempts}"
                if isinstance(attempt_count, int) and isinstance(max_attempts, int)
                else ""
            ),
            wait=wait,
            standing=standing,
            cancelling=bool(raw.get("cancelRequested")),
            outcome=_outcome(raw, names) if finished is not None else "",
            finished_at=finished,
            **(usage.get(int(raw.get("id") or 0), {}) if state in ACTIVE_STATES else {}),
        )
        if state in ACTIVE_STATES:
            running.append(job)
        elif state == LOST_CONTACT:
            attention.append(job)
        elif waiting:
            sequence = raw.get("readySequence")
            queued.append(((
                _STANDINGS.index(standing), -job.priority,
                sequence if isinstance(sequence, int) else float("inf"), job.id,
            ), job))
        else:
            recent.append(job)

    queued.sort(key=lambda entry: entry[0])
    running.sort(key=lambda job: job.since or 0.0)
    recent.sort(key=lambda job: -(job.finished_at or 0.0))
    reservation = view.get("reservation") or {}
    limit = view.get("effectiveLimit")
    return QueueSnapshot(
        connected=True,
        error=None,
        running=tuple(running),
        queued=tuple(job for _, job in queued),
        attention=tuple(attention),
        recent=tuple(recent[:RECENT]),
        active_leases=int(view.get("activeLeases") or 0),
        effective_limit=int(limit) if isinstance(limit, int) else None,
        paused=bool(view.get("paused")),
        admission_blocked=bool(view.get("admissionBlocked")),
        protected_job=reservation.get("protectedJob"),
        updated_at=now,
    )


def encode_request(op: Mapping[str, Any], *, idempotency_key: str | None = None) -> bytes:
    """One length-prefixed mlqd request frame."""
    payload: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": uuid.uuid4().hex,
        "op": op,
    }
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    body = json.dumps(payload, separators=(",", ":")).encode()
    return struct.pack(">I", len(body)) + body


def subscribe_request() -> bytes:
    """The single framed request that turns a connection into a subscription."""
    return encode_request({"type": "subscribe"})


class QueueError(Exception):
    """An mlqd mutation failed, or the daemon could not be reached."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def act(
    action: str,
    job: int | None = None,
    path: Path | None = None,
    *,
    timeout: float = 5.0,
) -> None:
    """Do one of :data:`JOB_ACTIONS` to a job, or of :data:`QUEUE_ACTIONS` to the queue.

    Cancelling queued or held work ends it at once. Running work is signalled and
    stays live until its process group drains.
    """
    op: dict[str, Any] = {"type": action}
    if action in JOB_ACTIONS:
        if job is None or job < 1:
            raise QueueError(f"invalid job id {job}", "invalid_argument")
        op["job"] = job
        if action == "cancel":
            op["force"] = False
    elif action not in QUEUE_ACTIONS or job is not None:
        raise QueueError(f"unknown queue action {action!r}", "invalid_argument")
    request = encode_request(op, idempotency_key=uuid.uuid4().hex)
    check_reply(_exchange(request, path or socket_path(), timeout),
                "job" if action in JOB_ACTIONS else "paused")


def _exchange(request: bytes, target: Path, timeout: float) -> bytes:
    """Send one request on a connection of its own and return the reply frame."""
    if not target.exists():
        # Without its path: whoever the queue page is shared with may read this.
        raise QueueError("mlq is not running")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(target))
            sock.sendall(request)
            frame = read_frame(sock)
    except TimeoutError as exc:
        raise QueueError("mlqd did not answer") from exc
    except (OSError, struct.error) as exc:
        raise QueueError(str(exc) or exc.__class__.__name__) from exc
    if not frame:
        raise QueueError("mlqd sent no reply")
    return frame


def check_reply(frame: bytes, expected: str) -> Mapping[str, Any]:
    """The reply in ``frame``, or QueueError if mlqd refused or answered otherwise."""
    try:
        payload = json.loads(frame)
    except ValueError as exc:
        raise QueueError(f"mlqd sent an unreadable reply: {exc}") from exc
    error = payload.get("error")
    if error:
        raise QueueError(
            f"{error.get('code', 'error')}: {error.get('message', '')}",
            error.get("code"),
        )
    reply = payload.get("reply") or {}
    if reply.get("type") != expected:
        raise QueueError(f"unexpected reply {reply.get('type')!r}")
    return reply


def read_frame(sock: socket.socket) -> bytes | None:
    """Read one length-prefixed frame.

    Returns ``None`` when mlqd closed the connection and ``b""`` when the socket
    was simply idle - an idle queue pushes nothing for hours, so that is the
    normal case, not an error.
    """
    header = _read_exactly(sock, 4, idle_ok=True)
    if header is None:
        return None
    if not header:
        return b""
    (length,) = struct.unpack(">I", header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ConnectionError(f"mlqd sent a {length} byte frame; connection out of sync")
    body = _read_exactly(sock, length)
    if body is None:
        return None
    if len(body) != length:
        raise ConnectionError("mlqd truncated a frame; connection out of sync")
    return body


def _read_exactly(sock: socket.socket, count: int, idle_ok: bool = False) -> bytes | None:
    """Read ``count`` bytes; ``None`` on close, ``b""`` when nothing was in flight.

    ``idle_ok`` applies to the frame header only: a body that starts late is still
    a body, and waiting for it (up to ``MID_FRAME_TIMEOUT``) beats tearing down a
    healthy subscription.
    """
    chunks: list[bytes] = []
    remaining = count
    deadline = time.monotonic() + MID_FRAME_TIMEOUT
    while remaining:
        try:
            chunk = sock.recv(remaining)
        except TimeoutError:
            if idle_ok and not chunks:
                return b""  # idle: no frame in flight
            if time.monotonic() > deadline:
                # A half-open socket can stop mid-frame; do not wait forever.
                raise ConnectionError("mlqd stopped mid-frame") from None
            continue
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def status_view(frame: bytes) -> Mapping[str, Any]:
    """Extract the ``status`` view from a response frame, or raise ConnectionError."""
    payload = json.loads(frame)
    error = payload.get("error")
    if error:
        raise ConnectionError(f"{error.get('code', 'error')}: {error.get('message', '')}")
    reply = payload.get("reply") or {}
    if reply.get("type") != "status":
        raise ConnectionError(f"unexpected reply {reply.get('type')!r} on the subscription")
    return reply


class QueueSubscriber(threading.Thread):
    """Keeps a live mlqd subscription and exposes the latest snapshot."""

    def __init__(
        self,
        path: Path,
        board_dirs: Callable[[], Mapping[str, Path]],
        on_change: Callable[[], None] | None = None,
        writing: Callable[[], AbstractSet[str]] | None = None,
        watched: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(name="tensorwatch-queue", daemon=True)
        self._path = path
        self._board_dirs = board_dirs
        #: Boards currently receiving data; breaks attribution ties.
        self._writing = writing or (lambda: frozenset())
        self._on_change = on_change
        #: Whether anyone is looking; usage is only measured for them.
        self._watched = watched or (lambda: False)
        self._meter = threading.Thread(
            target=self._measure, name="tensorwatch-queue-usage", daemon=True
        )
        self._snapshot = QueueSnapshot()
        #: Last view received, kept so a registry reload can re-match boards
        #: without waiting for the queue to change.
        self._view: Mapping[str, Any] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None

    # ------------------------------------------------------------------ access

    def snapshot(self) -> QueueSnapshot:
        with self._lock:
            return self._snapshot

    def check_unstarted(self, job: int, seen: str) -> None:
        """Refuse to cancel a job that began running after the asker last looked.

        They were told it only leaves the queue; now it would end a run. A page
        on a phone that just woke can be that far behind.
        """
        if seen in ACTIVE_STATES:
            return
        for current in self.snapshot().running:
            if current.id == job:
                raise QueueError(f"{current.name} is running by now, so it was not stopped", "invalid_state")

    def refresh(self) -> None:
        """Re-parse the last view, e.g. after the registry gained a board."""
        with self._lock:
            view = self._view
        if view is not None:
            self._absorb(view)

    def shutdown(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # ------------------------------------------------------------------- loop

    def run(self) -> None:
        self._meter.start()
        attempt = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._session()
                attempt = 0
            except Exception as exc:  # a bad frame must degrade, not kill the thread
                if self._stop.is_set():
                    return  # shutdown() ended the session; mlq is fine
                self._degrade(str(exc) or exc.__class__.__name__)
                # A session that ran for a while was healthy; do not inherit the
                # delay from an older outage.
                attempt = 0 if time.monotonic() - started >= STABLE_SESSION else attempt + 1
            if self._stop.is_set():
                return
            delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
            self._stop.wait(delay)

    def _session(self) -> None:
        if not self._path.exists():
            raise ConnectionError(f"mlqd socket not found at {self._path}")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            self._sock = sock
            sock.settimeout(READ_TIMEOUT)
            sock.connect(str(self._path))
            sock.sendall(subscribe_request())
            while not self._stop.is_set():
                frame = read_frame(sock)
                if frame is None:
                    raise ConnectionError("mlqd closed the subscription")
                if not frame:
                    continue  # read timeout: an idle queue simply sends nothing
                self._absorb(status_view(frame))
        self._sock = None

    def _absorb(self, view: Mapping[str, Any]) -> None:
        fresh = parse(view, self._board_dirs(), self._writing())
        with self._lock:
            changed = fresh.signature != self._snapshot.signature
            self._snapshot = fresh
            self._view = view
        if changed and self._on_change is not None:
            self._on_change()

    def _measure(self) -> None:
        """Keep running jobs' usage current while someone watches."""
        while not self._stop.wait(USAGE_INTERVAL):
            snapshot = self.snapshot()
            if not snapshot.connected or not snapshot.running or not self._watched():
                continue
            try:
                frame = _exchange(encode_request({"type": "status"}), self._path, READ_TIMEOUT)
                self._absorb_usage(status_view(frame))
            except (QueueError, ConnectionError, ValueError):
                continue  # the subscription reports a daemon that is gone

    def _absorb_usage(self, view: Mapping[str, Any]) -> None:
        """Take only the readings: the subscription alone says what the queue is.

        This view was read on another connection, so it can be older than the
        last pushed one, and must not bring back a job that has since ended.
        """
        usage = _usage(view)
        with self._lock:
            if self._view is not None:
                self._view = {**self._view, "telemetry": view.get("telemetry")}
            before = self._snapshot.running
            running = tuple(replace(job, **usage.get(job.id, {})) for job in before)
            self._snapshot = replace(self._snapshot, running=running)
        if running != before and self._on_change is not None:
            self._on_change()

    def _degrade(self, message: str) -> None:
        """Mark the queue offline but keep the last jobs, labelled as stale."""
        with self._lock:
            previous = self._snapshot
            self._snapshot = replace(
                previous, connected=False, error=message, updated_at=time.time()
            )
            changed = previous.signature != self._snapshot.signature
        if changed and self._on_change is not None:
            self._on_change()


def start(
    path: Path | None,
    board_dirs: Callable[[], Mapping[str, Path]],
    on_change: Callable[[], None] | None = None,
    writing: Callable[[], AbstractSet[str]] | None = None,
    watched: Callable[[], bool] | None = None,
) -> QueueSubscriber:
    """Start a subscriber thread; it reconnects on its own if mlqd is absent."""
    subscriber = QueueSubscriber(path or socket_path(), board_dirs, on_change, writing, watched)
    subscriber.start()
    return subscriber


def one_shot(
    path: Path | None = None,
    board_dirs: Mapping[str, Path] | None = None,
    timeout: float = 5.0,
) -> QueueSnapshot:
    """Single snapshot for CLI use, without a background thread."""
    target = path or socket_path()
    if not target.exists():
        return QueueSnapshot(error=f"mlqd socket not found at {target}", updated_at=time.time())
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(target))
            sock.sendall(subscribe_request())
            frame = read_frame(sock)
            if not frame:
                raise ConnectionError("mlqd sent no snapshot")
            return parse(status_view(frame), board_dirs or {})
    except (OSError, ConnectionError, json.JSONDecodeError, struct.error) as exc:
        return QueueSnapshot(error=str(exc), updated_at=time.time())


__all__: Sequence[str] = (
    "QueueError",
    "QueueJob",
    "QueueSnapshot",
    "QueueSubscriber",
    "act",
    "check_reply",
    "encode_request",
    "one_shot",
    "parse",
    "socket_path",
    "start",
    "status_view",
    "subscribe_request",
)
