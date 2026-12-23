"""Process supervision for registered TensorBoard boards.

One background thread owns every child process.  All mutation goes through a
queue so the HTTP handlers never touch process state directly, and every tick
publishes a status snapshot to subscribers (the dashboard's SSE stream), which
keeps the browser from polling.

Cold-start behaviour is deliberate: TensorBoard walks its whole logdir on start,
so spawning every board at once turns opening TensorWatch into an I/O storm.  Starts are
staggered and the number of simultaneously warming boards is capped.
"""

from __future__ import annotations

import errno
import json
import os
import queue
import resource
import signal
import socket
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping

from .config import BoardSpec, Config, log_dir
from . import activity, procstats
from .queue import JOB_LISTS

#: Log files are truncated-by-rotation at this size; TensorBoard is chatty on
#: reload errors, and a board can stay up for as long as a window is open.
LOG_ROTATE_BYTES = 8 * 1024 * 1024
#: Consecutive failed connect() probes tolerated on a live process before restart.
UNHEALTHY_STRIKES = 3
#: Bytes of a rotated log kept in ``<board>.log.1``.
LOG_KEEP_BYTES = 512 * 1024
#: Resource sampling is cheaper than a tick but not free; sample at this period.
STATS_INTERVAL = 5.0
MAX_BACKOFF = 60.0
#: A board that stayed up this long is considered healthy again (backoff reset).
STABLE_AFTER = 300.0
PROBE_TIMEOUT = 0.25
#: Descriptors a board may need: one per event file, plus headroom.
WANTED_NOFILE = 65536
TERM_GRACE = 10.0

Action = Literal["start", "stop", "restart", "demand", "renew"]
#: What a peer TensorWatch can rely on in this manager's HTTP API: board
#: origins through the dashboard port, ``host`` in each board's status, and
#: peer streams. A peer refuses anything older.
API_VERSION = 2


class State(str, Enum):
    disabled = "disabled"
    stopped = "stopped"
    starting = "starting"
    running = "running"
    backoff = "backoff"
    failed = "failed"


@dataclass(frozen=True, slots=True)
class BoardStatus:
    """Serializable snapshot of one board."""

    name: str
    state: str
    port: int
    #: The board's own port, for tools on this machine. Browsers use the
    #: board's origin instead: ``http://<host>.localhost:<dashboard port>/``.
    url: str
    host: str
    target: str
    description: str
    autostart: str
    enabled: bool
    pid: int | None
    since: float | None
    restarts: int
    last_exit: int | None
    message: str
    log_path: str
    rss_bytes: int | None
    cpu_percent: float | None
    idle_timeout: float
    demanded_ago: float | None
    #: When a backed-off or failed board is next tried (epoch seconds), else None.
    next_attempt: float | None
    #: Newest event-file write under the logdir, and whether that counts as live.
    last_event: float | None
    writing: bool

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class _Runtime:
    """Mutable per-board bookkeeping owned by the supervisor thread."""

    spec: BoardSpec
    state: State = State.stopped
    proc: subprocess.Popen[bytes] | None = None
    log: Any = None
    since: float | None = None
    running_since: float | None = None
    restarts: int = 0
    last_exit: int | None = None
    message: str = ""
    next_attempt: float = 0.0
    strikes: int = 0
    #: ``None`` follows the autostart policy; ``True``/``False`` are explicit
    #: user overrides from the dashboard or CLI.
    override: bool | None = None
    last_demand: float = 0.0
    rss_bytes: int | None = None
    cpu_percent: float | None = None
    _cpu_prev: tuple[float, float] | None = None

    @property
    def pgid(self) -> int | None:
        return self.proc.pid if self.proc and self.proc.poll() is None else None


def raise_file_limit(target: int = WANTED_NOFILE) -> tuple[int, int]:
    """Lift this process's file-descriptor soft limit; children inherit it.

    TensorBoard's data server keeps one descriptor per event file, so a logdir
    with a few thousand runs exhausts the usual soft limit of 1024 and the board
    silently serves nothing ("No dashboards are active for the current data set").
    Returns the (soft, hard) limit in force afterwards.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = min(target, hard) if hard != resource.RLIM_INFINITY else target
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (ValueError, OSError):
            return soft, hard
        return wanted, hard
    return soft, hard


def probe(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    """True when something accepts TCP on the board's port."""
    target = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    try:
        with socket.create_connection((target, port), timeout):
            return True
    except OSError:
        return False


class Supervisor:
    """Owns the child processes for every enabled board."""

    def __init__(
        self,
        config: Config,
        queue_source: Callable[[], Any] | None = None,
        activity_source: Callable[[], Mapping[str, Any]] | None = None,
        defer_boards: bool = False,
    ) -> None:
        self._config = config
        #: Whether ``always`` boards run yet. A manager started on demand waits
        #: for a visitor who came for boards: checking the queue from a phone
        #: must not load every TensorBoard on a machine that is busy training.
        self._boards_wanted = not defer_boards
        #: Optional callable returning the remotes' state for the dashboard.
        self._remote_source: Callable[[], Any] | None = None
        #: Optional callable returning per-board logdir activity; this is what makes
        #: a row say "data is arriving", independent of who launched the run.
        self._activity_source = activity_source
        #: Optional callable returning the current mlq queue snapshot; it rides
        #: along in the same state payload so the dashboard needs one stream.
        self._queue_source = queue_source
        self._boards: dict[str, _Runtime] = {}
        self._order: list[str] = []
        self._requests: queue.Queue[tuple[Action, str]] = queue.Queue()
        self._subscribers: set[queue.Queue[str]] = set()
        #: Streams held by another TensorWatch that shows this one's boards.
        #: They follow along but are not windows: a peer whose network vanished
        #: can keep a stream open for many minutes, so peers keep this manager
        #: up by asking regularly instead (see :meth:`touch`).
        self._peers: set[queue.Queue[str]] = set()
        #: Streams of the queue page, which get the queue and nothing else.
        self._queue_viewers: set[queue.Queue[str]] = set()
        #: The queue frame last pushed, without its timestamps.
        self._queue_sent = ""
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="tensorwatch-supervisor", daemon=True
        )
        self._last_spawn = 0.0
        self._last_stats = 0.0
        self._last_publish = 0.0
        #: When the manager last had a reason to stay up: a dashboard dropping
        #: its stream, or any control request (a CLI call counts as a visitor).
        self._last_seen = time.monotonic()
        #: The same, counting only windows on this machine, not peers or the
        #: CLI. A manager starts with none: if another machine's ``remote hello``
        #: started it, connecting to its own remotes would be wrong.
        self._last_window = float("-inf")
        #: The same, counting only windows that show boards, not the queue page.
        self._last_board_window = float("-inf")
        self._pending_config: Config | None = None
        self._snapshot: tuple[BoardStatus, ...] = ()
        self._activity: Mapping[str, Any] = {}
        self._apply_config(config)

    def set_queue_source(self, source: Callable[[], Any] | None) -> None:
        self._queue_source = source

    def set_activity_source(self, source: Callable[[], Mapping[str, Any]] | None) -> None:
        self._activity_source = source

    def set_remote_source(self, source: Callable[[], Any] | None) -> None:
        self._remote_source = source

    @property
    def watchers(self) -> int:
        """Number of connected dashboards (SSE subscribers that are not peers)."""
        with self._lock:
            return len(self._subscribers) - len(self._peers)

    @property
    def watched(self) -> bool:
        """Whether anyone follows along, here or through a peer."""
        with self._lock:
            return bool(self._subscribers)

    def touch(self, peer: bool = False, boards: bool = True) -> None:
        """Note a control request, so a CLI call does not race the idle exit.

        A ``peer`` is another TensorWatch showing this one's boards: it keeps
        this manager up, but is not a window here. Counting it as one would let
        two machines that list each other as remotes keep each other up forever.
        A request with ``boards`` false (the queue page) does not start the
        ``always`` boards of a manager that waits for a visitor to want them.
        """
        now = time.monotonic()
        with self._lock:
            self._last_seen = now
            if not peer:
                self._last_window = now
                if boards:
                    self._last_board_window = now
        if boards:
            self.want_boards()

    def want_boards(self) -> None:
        """Start the ``always`` boards of a manager that waited for a visitor to
        want them. Unlike :meth:`touch`, this does not keep the manager up."""
        with self._lock:
            wake = not self._boards_wanted
            self._boards_wanted = True
        if wake:
            self._wake.set()

    def idle_for(self) -> float:
        """Seconds since the last dashboard disconnected or request arrived.

        Zero while any dashboard is connected: an open window, even a hidden
        one, is what keeps the manager and its boards alive.
        """
        with self._lock:
            if len(self._subscribers) > len(self._peers):
                return 0.0
            return max(0.0, time.monotonic() - self._last_seen)

    def window_idle_for(self) -> float:
        """Like :meth:`idle_for`, but only windows on this machine count.

        This is what decides whether to connect to remotes: a peer asking for
        this machine's boards does not make it want another machine's.
        """
        with self._lock:
            if len(self._subscribers) > len(self._peers):
                return 0.0
            return max(0.0, time.monotonic() - self._last_window)

    def board_window_idle_for(self) -> float:
        """Like :meth:`window_idle_for`, but the queue page does not count.

        This is what decides whether remotes are asked for their boards.
        """
        with self._lock:
            if self._subscribers - self._peers - self._queue_viewers:
                return 0.0
            return max(0.0, time.monotonic() - self._last_board_window)

    def publish(self) -> None:
        """Push a state frame without touching child state.

        Called from the queue poller thread, so it only re-encodes the snapshot
        the supervisor thread already built.
        """
        with self._lock:
            self._last_publish = time.time()
            self._broadcast(self._snapshot)

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> None:
        self._thread.start()

    def shutdown(self, timeout: float = TERM_GRACE + 5.0) -> None:
        self._stopping.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        self._terminate_all("manager shutting down")

    # ------------------------------------------------------------------ queries

    @property
    def config(self) -> Config:
        with self._lock:
            return self._config

    def snapshot(self) -> tuple[BoardStatus, ...]:
        with self._lock:
            return self._snapshot

    def log_tail(self, name: str, lines: int = 200) -> str:
        spec = self.config.board(name)
        if spec is None:
            raise KeyError(name)
        path = spec.log_path
        if not path.exists():
            return ""
        # Read only the tail: these files can be megabytes.
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            block = min(size, max(4096, lines * 400))
            handle.seek(size - block)
            data = handle.read()
        text = data.decode("utf-8", "replace")
        return "\n".join(text.splitlines()[-lines:])

    # ----------------------------------------------------------------- commands

    def request(self, action: Action, name: str) -> None:
        if name not in self._boards:
            raise KeyError(name)
        self._requests.put((action, name))
        self._wake.set()

    def reload(self, config: Config) -> None:
        """Queue a registry reload; applied by the supervisor thread."""
        with self._lock:
            self._pending_config = config
        self._wake.set()
        if not self._thread.is_alive():
            self._absorb_pending()

    # ------------------------------------------------------------------- events

    def subscribe(self, peer: bool = False, queue_only: bool = False) -> queue.Queue[str]:
        channel: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add(channel)
            if peer:
                self._peers.add(channel)
            if queue_only:
                self._queue_viewers.add(channel)
                # This viewer starts from now, perhaps ahead of the frame last
                # pushed: going back to that one is news to them.
                self._queue_sent = ""
            # Enqueue the first frame while holding the lock: a publish that
            # starts right after the add must not overtake this snapshot.
            payload = self._payload(self._snapshot)
            channel.put_nowait(_dump(_queue_view(payload) if queue_only else payload))
        return channel

    def unsubscribe(self, channel: queue.Queue[str]) -> None:
        now = time.monotonic()
        with self._lock:
            self._last_seen = now
            if channel not in self._peers:
                self._last_window = now
                if channel not in self._queue_viewers:
                    self._last_board_window = now
            for group in (self._subscribers, self._peers, self._queue_viewers):
                group.discard(channel)

    # -------------------------------------------------------------- internals

    def _apply_config(self, config: Config) -> None:
        """Reconcile runtimes with the (possibly reloaded) registry."""
        specs = {spec.name: spec for spec in config.boards}
        for name in list(self._boards):
            if name not in specs:
                self._terminate(self._boards.pop(name), "board removed from registry")
        for name, spec in specs.items():
            runtime = self._boards.get(name)
            if runtime is None:
                self._boards[name] = _Runtime(spec=spec)
                continue
            if runtime.spec != spec:
                restart_needed = (
                    runtime.spec.argv() != spec.argv()
                    or runtime.spec.cwd != spec.cwd
                    or dict(runtime.spec.env) != dict(spec.env)
                )
                if runtime.spec.autostart != spec.autostart:
                    # A policy change re-declares intent, so the ad-hoc start/stop
                    # override from the dashboard must not outlive it.  A running
                    # board that just became `on_demand` keeps its full idle
                    # window instead of being reclaimed the same second.
                    runtime.override = None
                    if spec.autostart == "on_demand" and runtime.proc is not None:
                        runtime.last_demand = time.time()
                runtime.spec = spec
                if restart_needed and runtime.proc is not None:
                    self._terminate(runtime, "restarting: configuration changed")
                    runtime.state = State.stopped
        self._order = [spec.name for spec in config.boards]
        self._refresh_snapshot(force=True)

    def _absorb_pending(self) -> None:
        with self._lock:
            pending, self._pending_config = self._pending_config, None
            if pending is not None:
                self._config = pending
        if pending is not None:
            self._apply_config(pending)

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                self._absorb_pending()
                self._drain_requests()
                self._tick()
            except Exception as exc:  # never let the supervisor thread die
                self._note_error(exc)
            self._wake.wait(self.config.server.poll_interval)
            self._wake.clear()
        self._terminate_all("manager shutting down")
        self._refresh_snapshot(force=True)

    def _note_error(self, exc: Exception) -> None:
        path = log_dir() / "supervisor.log"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%F %T')} supervisor error: {exc!r}\n")

    def _drain_requests(self) -> None:
        while True:
            try:
                action, name = self._requests.get_nowait()
            except queue.Empty:
                return
            runtime = self._boards.get(name)
            if runtime is None:
                continue
            now = time.time()
            if action == "demand":
                runtime.last_demand = now
                if runtime.override is False:
                    runtime.override = None
            elif action == "renew" and runtime.override is not False:
                runtime.last_demand = now
            elif action == "start":
                runtime.override = True
                runtime.next_attempt = 0.0
                runtime.restarts = 0
                runtime.last_demand = now
            elif action == "stop":
                runtime.override = False
                runtime.last_demand = 0.0
                self._terminate(runtime, "stopped on request")
                runtime.state = State.stopped
            elif action == "restart":
                # `last_demand = now` below is enough to bring an on_demand board
                # back, so only a manual board needs to be pinned running.
                if runtime.override is None and runtime.spec.autostart == "manual":
                    runtime.override = True
                runtime.next_attempt = 0.0
                runtime.restarts = 0
                runtime.last_demand = now
                self._terminate(runtime, "restarting on request")
                runtime.state = State.stopped

    def _desired(self, runtime: _Runtime, now: float) -> bool:
        spec = runtime.spec
        if not spec.enabled:
            return False
        if runtime.override is not None:
            return runtime.override
        if spec.autostart == "always":
            return self._boards_wanted
        if spec.autostart == "on_demand":
            if runtime.state is State.starting:
                # A board that is still scanning its logdir must not be killed
                # because the demand aged out while it warmed up.
                return True
            return bool(runtime.last_demand) and (now - runtime.last_demand) < spec.idle_timeout
        return False

    def _tick(self) -> None:
        now = time.time()
        server = self.config.server
        warming = sum(1 for r in self._boards.values() if r.state is State.starting)

        for name in self._order:
            runtime = self._boards.get(name)
            if runtime is None:
                continue
            desired = self._desired(runtime, now)
            alive = runtime.proc is not None and runtime.proc.poll() is None

            if not desired:
                if runtime.proc is not None:
                    reason = (
                        "stopped: idle" if runtime.spec.autostart == "on_demand" else "stopped"
                    )
                    self._terminate(runtime, reason)
                runtime.state = State.disabled if not runtime.spec.enabled else State.stopped
                # A crash streak ends when the board is no longer wanted; otherwise
                # the next wake would start out backed off and read as a crash loop.
                runtime.restarts = 0
                runtime.next_attempt = 0.0
                continue

            if alive:
                self._check_health(runtime, now)
                continue

            if runtime.proc is not None:  # exited on its own
                self._handle_exit(runtime, now)
                continue

            if now < runtime.next_attempt:
                runtime.state = State.backoff if runtime.restarts else runtime.state
                continue
            if warming >= server.max_warming:
                continue
            if now - self._last_spawn < server.start_stagger:
                continue
            if self._spawn(runtime, now):
                warming += 1

        self._sample_resources(now)
        self._refresh_snapshot()

    def _check_health(self, runtime: _Runtime, now: float) -> None:
        spec = runtime.spec
        listening = probe(spec.host, spec.port)
        if runtime.state is State.starting:
            if listening:
                runtime.state = State.running
                runtime.running_since = now
                runtime.strikes = 0
                runtime.message = "serving"
            elif runtime.since is not None and now - runtime.since > spec.start_timeout:
                self._terminate(runtime, f"start timed out after {spec.start_timeout:.0f}s")
                runtime.state = State.failed
                runtime.restarts += 1
                runtime.next_attempt = now + self._backoff(runtime.restarts)
            return

        if listening:
            runtime.strikes = 0
            runtime.state = State.running
            if runtime.running_since and now - runtime.running_since > STABLE_AFTER:
                runtime.restarts = 0
            return

        runtime.strikes += 1
        if runtime.strikes >= UNHEALTHY_STRIKES:
            self._terminate(runtime, "restarting: port stopped accepting connections")
            runtime.state = State.stopped
            runtime.strikes = 0
            # Same accounting as a crash: a board that keeps wedging must back off
            # instead of cold-restarting (and rescanning its logdir) every tick.
            runtime.restarts += 1
            runtime.next_attempt = now + self._backoff(runtime.restarts)

    def _handle_exit(self, runtime: _Runtime, now: float) -> None:
        assert runtime.proc is not None
        code = runtime.proc.returncode
        runtime.last_exit = code
        self._close_log(runtime)
        runtime.proc = None
        runtime.restarts += 1
        delay = self._backoff(runtime.restarts)
        runtime.next_attempt = now + delay
        runtime.state = State.backoff
        tail = self._first_error_line(runtime.spec)
        runtime.message = (
            f"exited with code {code}; retrying in {delay:.0f}s" + (f" - {tail}" if tail else "")
        )

    def _first_error_line(self, spec: BoardSpec) -> str:
        try:
            lines = [line for line in self.log_tail(spec.name, 40).splitlines() if line.strip()]
        except (KeyError, OSError):
            return ""
        for line in reversed(lines):
            if not line.startswith("--- tensorwatch"):
                return line[:200]
        return ""

    @staticmethod
    def _backoff(restarts: int) -> float:
        return min(MAX_BACKOFF, 2.0 ** min(restarts, 6))

    def _spawn(self, runtime: _Runtime, now: float) -> bool:
        spec = runtime.spec
        if spec.logdir is not None and not spec.logdir.exists():
            runtime.state = State.failed
            runtime.message = f"logdir does not exist: {spec.logdir}"
            runtime.next_attempt = now + 30.0
            return False
        if probe(spec.host, spec.port):
            runtime.state = State.failed
            runtime.message = f"port {spec.port} is already in use by another process"
            runtime.next_attempt = now + 30.0
            return False

        log = self._open_log(spec)
        argv = spec.argv()
        log.write(
            f"\n--- tensorwatch {time.strftime('%F %T')} start: {' '.join(argv)}\n".encode()
        )
        log.flush()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(spec.cwd) if spec.cwd else None,
                env=spec.process_env(),
                start_new_session=True,
            )
        except OSError as exc:
            log.write(f"--- tensorwatch spawn failed: {exc}\n".encode())
            log.close()
            runtime.state = State.failed
            runtime.message = f"cannot start {spec.command[0]!r}: {exc.strerror or exc}"
            runtime.next_attempt = now + 30.0
            return False

        runtime.proc = proc
        runtime.log = log
        runtime.state = State.starting
        runtime.since = now
        runtime.running_since = None
        runtime.message = "starting: scanning logdir"
        runtime._cpu_prev = None
        self._last_spawn = now
        return True

    def _open_log(self, spec: BoardSpec):
        path = spec.log_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists() and path.stat().st_size > LOG_ROTATE_BYTES:
            path.replace(path.with_suffix(".log.1"))
        # These logs carry the full child command line and every logdir path, so
        # tighten both the file and a directory created by an older version.
        os.chmod(path.parent, 0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "wb", buffering=0)

    def _rotate_live_logs(self) -> None:
        """Trim the log of a long-running board without disturbing its writer.

        A board can stay up for days behind an open window, so rotation cannot only happen at
        spawn.  The handle is ``O_APPEND`` in both the manager and the child, so
        keeping the tail and truncating in place is safe for both writers.
        """
        for runtime in self._boards.values():
            if runtime.log is None:
                continue
            path = runtime.spec.log_path
            try:
                if path.stat().st_size <= LOG_ROTATE_BYTES:
                    continue
                with path.open("rb") as handle:
                    handle.seek(-LOG_KEEP_BYTES, os.SEEK_END)
                    tail = handle.read()
                previous = path.with_suffix(".log.1")
                fd = os.open(previous, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as archive:
                    archive.write(tail)
                os.truncate(runtime.log.fileno(), 0)
                runtime.log.write(
                    f"--- tensorwatch {time.strftime('%F %T')} rotated; tail kept in {previous}\n".encode()
                )
            except OSError:
                continue

    def _close_log(self, runtime: _Runtime) -> None:
        if runtime.log is not None:
            try:
                runtime.log.close()
            except OSError:
                pass
            runtime.log = None

    def _terminate_all(self, reason: str) -> None:
        """Stop every board, signalling all of them before waiting on any.

        Sequential stops would add up their grace periods, and a manager going
        down holds the dashboard port (or the socket's queued connections) for
        that whole time.
        """
        for runtime in self._boards.values():
            proc = runtime.proc
            if proc is not None and proc.poll() is None:
                self._signal_group(proc, signal.SIGTERM)
        for runtime in self._boards.values():
            self._terminate(runtime, reason)

    def _terminate(self, runtime: _Runtime, reason: str) -> None:
        proc = runtime.proc
        runtime.message = reason
        if proc is None:
            self._close_log(runtime)
            return
        if proc.poll() is None:
            self._signal_group(proc, signal.SIGTERM)
            try:
                proc.wait(TERM_GRACE)
            except subprocess.TimeoutExpired:
                self._signal_group(proc, signal.SIGKILL)
                try:
                    proc.wait(5.0)
                except subprocess.TimeoutExpired:
                    pass
        runtime.last_exit = proc.returncode
        runtime.proc = None
        runtime.since = None
        runtime.running_since = None
        runtime.rss_bytes = None
        runtime.cpu_percent = None
        runtime._cpu_prev = None
        self._close_log(runtime)

    @staticmethod
    def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except OSError as exc:
            if exc.errno not in (errno.ESRCH, errno.EPERM):
                raise
            try:
                proc.send_signal(sig)
            except OSError:
                pass

    def _sample_resources(self, now: float) -> None:
        if now - self._last_stats < STATS_INTERVAL:
            return
        self._last_stats = now
        self._rotate_live_logs()
        groups = {r.pgid: r for r in self._boards.values() if r.pgid}
        samples = procstats.sample(groups.keys())
        for pgid, runtime in groups.items():
            entry = samples.get(pgid)
            if entry is None:
                runtime.rss_bytes = None
                runtime.cpu_percent = None
                continue
            runtime.rss_bytes = entry.rss_bytes
            previous = runtime._cpu_prev
            runtime._cpu_prev = (now, entry.cpu_seconds)
            if previous is not None and now > previous[0]:
                delta = (entry.cpu_seconds - previous[1]) / (now - previous[0])
                runtime.cpu_percent = max(0.0, round(delta * 100.0, 1))

    # ---------------------------------------------------------------- snapshots

    def _status(self, runtime: _Runtime, now: float) -> BoardStatus:
        spec = runtime.spec
        sample = self._activity.get(spec.name)
        return BoardStatus(
            name=spec.name,
            state=runtime.state.value,
            port=spec.port,
            url=spec.url,
            host=self._config.hosts.get(spec.name, ""),
            target=spec.target,
            description=spec.description,
            autostart=spec.autostart,
            enabled=spec.enabled,
            pid=runtime.pgid,
            since=runtime.since,
            restarts=runtime.restarts,
            last_exit=runtime.last_exit,
            message=runtime.message,
            log_path=str(spec.log_path),
            rss_bytes=runtime.rss_bytes,
            cpu_percent=runtime.cpu_percent,
            idle_timeout=spec.idle_timeout,
            demanded_ago=(now - runtime.last_demand) if runtime.last_demand else None,
            next_attempt=(
                runtime.next_attempt
                if runtime.state in (State.backoff, State.failed) and runtime.next_attempt > now
                else None
            ),
            last_event=sample.mtime if sample is not None else None,
            writing=activity.writing(sample, now),
        )

    def _refresh_snapshot(self, force: bool = False) -> None:
        """Rebuild the board snapshot (supervisor thread only) and publish it."""
        now = time.time()
        self._activity = self._activity_source() if self._activity_source is not None else {}
        fresh = tuple(
            self._status(self._boards[name], now) for name in self._order if name in self._boards
        )
        with self._lock:
            changed = (
                force
                or self._significant(self._snapshot) != self._significant(fresh)
                # resource counters change every tick; refresh viewers on a slower
                # cadence instead of pushing a frame for every byte of RSS.
                or now - self._last_publish >= STATS_INTERVAL
            )
            self._snapshot = fresh
            if not changed:
                return
            self._last_publish = now
            self._broadcast(fresh)

    def _broadcast(self, statuses: tuple[BoardStatus, ...]) -> None:
        """Push the state to every stream.

        Call with the lock held, so that frames from two threads arrive in the
        order they were made: the queue page gets no later one to set it right.
        """
        payload = self._payload(statuses)
        if dashboards := self._subscribers - self._queue_viewers:
            _push(_dump(payload), dashboards)
        if self._queue_viewers:
            # Boards' memory and CPU push a frame every few seconds; a phone
            # is only woken when the queue itself says something new.
            view = _queue_view(payload)
            content = _dump({**view, "now": None})
            if content != self._queue_sent:
                self._queue_sent = content
                _push(_dump(view), self._queue_viewers)

    @staticmethod
    def _significant(statuses: Iterable[BoardStatus]) -> tuple[Any, ...]:
        """Fields worth waking the browser for (resource counters are not)."""
        return tuple(
            (s.name, s.state, s.pid, s.message, s.restarts, s.enabled, s.port, s.writing,
             s.next_attempt, s.host)
            for s in statuses
        )

    def _payload(self, statuses: tuple[BoardStatus, ...]) -> dict[str, Any]:
        server = self._config.server
        snapshot = self._queue_source() if self._queue_source is not None else None
        remotes = self._remote_source() if self._remote_source is not None else []
        return {
            "api": API_VERSION,
            "boards": [status.to_json() for status in statuses],
            "queue": snapshot.to_json() if snapshot is not None else None,
            "remotes": remotes,
            "server": {
                "keep_warm": server.keep_warm,
                "port": server.port,
                "config_path": str(self._config.path),
                "queue_visible": self._config.queue.visible,
                "idle_exit": server.idle_exit,
                "hostname": socket.gethostname(),
            },
            "now": time.time(),
        }

    def state_json(self, queue_only: bool = False) -> str:
        with self._lock:
            payload = self._payload(self._snapshot)
        return _dump(_queue_view(payload) if queue_only else payload)


def _dump(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"))


def _push(frame: str, channels: Iterable[queue.Queue[str]]) -> None:
    """Queue a frame for each stream. Each frame is the whole state, so one that
    has fallen behind loses its oldest, never this one."""
    for channel in channels:
        while True:
            try:
                channel.put_nowait(frame)
                break
            except queue.Full:
                try:
                    channel.get_nowait()
                except queue.Empty:
                    pass  # its reader caught up in between


#: What the queue page is told about a queue and its jobs: what it shows. People
#: the page is shared with see this, so paths, boards and error texts, which name
#: files and hosts, stay out. The dashboard has them.
_SHARED_QUEUE = ("connected", "active_leases", "effective_limit", "paused", "admission_blocked")
_SHARED_JOB = (
    "id", "name", "state", "priority", "reason", "project", "since", "queued_at", "time_limit",
    "attempts", "wait", "standing", "cancelling", "cpu", "vram", "memory", "outcome", "finished_at",
)


def _queue_view(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The part of the state the queue page shows: each machine's queue, no boards."""

    def pick(source: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
        # A key an older TensorWatch does not send stays absent: the page can tell.
        return {key: source[key] for key in keys if key in source}

    def trim(snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if snapshot is None:
            return None
        return pick(snapshot, _SHARED_QUEUE) | {
            key: [pick(job, _SHARED_JOB) for job in snapshot[key]] for key in JOB_LISTS if key in snapshot
        }

    def link_view(link: Mapping[str, Any]) -> dict[str, Any]:
        error = link.get("error")
        return {
            **pick(link, ("name", "label", "state", "enabled")),
            "error": {"kind": error.get("kind")} if error else None,
            "queue": trim(link.get("queue")),
        }

    return {
        "api": payload["api"],
        "queue": trim(payload["queue"]),
        "remotes": [link_view(link) for link in payload["remotes"]],
        "server": {"hostname": payload["server"]["hostname"]},
        "now": payload["now"],
    }
