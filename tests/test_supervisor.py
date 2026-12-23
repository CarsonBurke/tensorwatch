from __future__ import annotations

import json
import socket
from dataclasses import replace
from pathlib import Path
import time

import pytest

from conftest import wait_until
from tensorwatch import procstats
from tensorwatch.config import BoardSpec, Config, ServerSpec
from tensorwatch.queue import QueueSnapshot
from tensorwatch.supervisor import Supervisor, probe


def build(tmp_path, fake_tb, free_port, **board_kwargs) -> Config:
    logdir = tmp_path / "runs"
    logdir.mkdir(exist_ok=True)
    board = BoardSpec(
        name=board_kwargs.pop("name", "fake"),
        port=board_kwargs.pop("port", free_port()),
        logdir=logdir,
        command=tuple(fake_tb),
        start_timeout=board_kwargs.pop("start_timeout", 10.0),
        **board_kwargs,
    )
    server = ServerSpec(port=free_port(), poll_interval=0.1, start_stagger=0.0, max_warming=4)
    return Config(server=server, boards=(board,), path=tmp_path / "config.toml")


@pytest.fixture
def supervisor(home):
    created: list[Supervisor] = []

    def make(config: Config) -> Supervisor:
        sup = Supervisor(config)
        created.append(sup)
        sup.start()
        return sup

    yield make
    for sup in created:
        sup.shutdown()


def state_of(sup: Supervisor, name: str = "fake") -> str:
    for status in sup.snapshot():
        if status.name == name:
            return status.state
    return "missing"


def test_always_board_starts_and_stops_on_request(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port)
    sup = supervisor(cfg)
    board = cfg.boards[0]

    assert wait_until(lambda: state_of(sup) == "running"), sup.snapshot()
    status = sup.snapshot()[0]
    assert status.pid and status.port == board.port
    assert probe("127.0.0.1", board.port)
    assert "start:" in sup.log_tail("fake")

    sup.request("stop", "fake")
    assert wait_until(lambda: state_of(sup) == "stopped"), sup.snapshot()
    assert wait_until(lambda: not probe("127.0.0.1", board.port))
    assert sup.snapshot()[0].pid is None



def test_logs_are_private(tmp_path, fake_tb, free_port, supervisor):
    sup = supervisor(build(tmp_path, fake_tb, free_port))
    assert wait_until(lambda: state_of(sup) == "running")
    log = Path(sup.snapshot()[0].log_path)
    assert log.stat().st_mode & 0o777 == 0o600
    assert log.parent.stat().st_mode & 0o777 == 0o700

def test_resource_sampling_reports_memory(tmp_path, fake_tb, free_port, supervisor):
    sup = supervisor(build(tmp_path, fake_tb, free_port))
    assert wait_until(lambda: state_of(sup) == "running")
    status = wait_until(lambda: sup.snapshot()[0].rss_bytes and sup.snapshot()[0], timeout=20)
    assert status and status.rss_bytes > 1_000_000  # a python process is at least this big


def test_crash_lands_in_backoff_with_exit_code(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port, env={"FAKE_TB_EXIT": "3"})
    sup = supervisor(cfg)

    assert wait_until(lambda: state_of(sup) == "backoff"), sup.snapshot()
    status = sup.snapshot()[0]
    assert status.last_exit == 3
    assert status.restarts >= 1
    assert "exited with code 3" in status.message
    # The failure reason from the child's stderr is surfaced, not swallowed.
    assert "failing on purpose" in status.message
    assert "failing on purpose" in sup.log_tail("fake")
    # The countdown the dashboard shows comes from here, not the frozen message.
    # A board only reads as backoff while its next attempt is still ahead.
    assert status.next_attempt is not None
    assert status.next_attempt <= time.time() + 64


def test_start_timeout_kills_a_hung_board(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(
        tmp_path, fake_tb, free_port, env={"FAKE_TB_DELAY": "60"}, start_timeout=1.0
    )
    sup = supervisor(cfg)

    assert wait_until(lambda: state_of(sup) in ("failed", "backoff"), timeout=20), sup.snapshot()
    assert "timed out" in sup.snapshot()[0].message


def test_on_demand_board_starts_on_demand_and_stops_when_idle(
    tmp_path, fake_tb, free_port, supervisor
):
    cfg = build(tmp_path, fake_tb, free_port, autostart="on_demand", idle_timeout=3.0)
    sup = supervisor(cfg)
    time.sleep(0.4)
    assert state_of(sup) == "stopped"

    sup.request("demand", "fake")
    assert wait_until(lambda: state_of(sup) == "running"), sup.snapshot()
    # No further demand arrives, so the idle timeout must reclaim it.
    assert wait_until(lambda: state_of(sup) == "stopped", timeout=20), sup.snapshot()
    assert "idle" in sup.snapshot()[0].message


def test_a_queued_lease_renewal_does_not_cancel_stop(tmp_path, fake_tb, free_port, home):
    sup = Supervisor(build(tmp_path, fake_tb, free_port, autostart="on_demand"))

    sup.request("renew", "fake")
    sup._drain_requests()
    sup._refresh_snapshot(force=True)
    assert sup.snapshot()[0].demanded_ago is not None

    sup.request("stop", "fake")
    sup.request("renew", "fake")
    sup._drain_requests()
    sup._refresh_snapshot(force=True)
    assert sup.snapshot()[0].demanded_ago is None

    sup.request("demand", "fake")
    sup._drain_requests()
    sup._refresh_snapshot(force=True)
    assert sup.snapshot()[0].demanded_ago is not None


def test_an_idle_stop_ends_a_crash_streak(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port, autostart="on_demand", idle_timeout=1.0,
                env={"FAKE_TB_EXIT": "3"})
    sup = supervisor(cfg)
    sup.request("demand", "fake")
    assert wait_until(lambda: state_of(sup) == "backoff"), sup.snapshot()
    assert sup.snapshot()[0].restarts >= 1
    # Nobody renews the demand, so the board is let go; its next wake starts fresh.
    assert wait_until(lambda: state_of(sup) == "stopped", timeout=10), sup.snapshot()
    status = sup.snapshot()[0]
    assert status.restarts == 0
    assert status.next_attempt is None


def test_manual_board_only_starts_when_asked(tmp_path, fake_tb, free_port, supervisor):
    sup = supervisor(build(tmp_path, fake_tb, free_port, autostart="manual"))
    time.sleep(0.4)
    assert state_of(sup) == "stopped"

    sup.request("start", "fake")
    assert wait_until(lambda: state_of(sup) == "running"), sup.snapshot()



def test_restart_keeps_on_demand_policy(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port, autostart="on_demand", idle_timeout=3.0)
    sup = supervisor(cfg)
    sup.request("demand", "fake")
    assert wait_until(lambda: state_of(sup) == "running"), sup.snapshot()

    sup.request("restart", "fake")
    assert wait_until(lambda: state_of(sup) == "running", timeout=20), sup.snapshot()
    # A restart must not pin the board running: idle stop still applies.
    assert wait_until(lambda: state_of(sup) == "stopped", timeout=25), sup.snapshot()


def test_switching_to_on_demand_overrides_a_hand_start(tmp_path, fake_tb, free_port, supervisor):
    """Flipping the policy from the dashboard must govern a hand-started board."""
    cfg = build(tmp_path, fake_tb, free_port, autostart="manual", idle_timeout=3.0)
    sup = supervisor(cfg)
    sup.request("start", "fake")
    assert wait_until(lambda: state_of(sup) == "running"), sup.snapshot()

    board = replace(cfg.boards[0], autostart="on_demand")
    sup.reload(replace(cfg, boards=(board,)))
    # The running board keeps its idle window instead of dying the same second.
    time.sleep(0.6)
    assert state_of(sup) == "running", sup.snapshot()
    assert wait_until(lambda: state_of(sup) == "stopped", timeout=20), sup.snapshot()
    assert "idle" in sup.snapshot()[0].message


def test_switching_to_always_overrides_a_hand_stop(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port, autostart="on_demand", idle_timeout=3.0)
    sup = supervisor(cfg)
    sup.request("stop", "fake")
    time.sleep(0.4)
    assert state_of(sup) == "stopped"

    board = replace(cfg.boards[0], autostart="always")
    sup.reload(replace(cfg, boards=(board,)))
    assert wait_until(lambda: state_of(sup) == "running"), sup.snapshot()


def test_unhealthy_board_backs_off_instead_of_looping(tmp_path, fake_tb, free_port, supervisor):
    """A process that holds the port open but stops accepting must not hot-loop."""
    cfg = build(tmp_path, fake_tb, free_port)
    sup = supervisor(cfg)
    assert wait_until(lambda: state_of(sup) == "running")

    # Make every probe fail while the child stays alive.
    import tensorwatch.supervisor as supervisor_module

    original = supervisor_module.probe
    supervisor_module.probe = lambda host, port, timeout=0.25: False
    try:
        status = wait_until(
            lambda: next((s for s in sup.snapshot() if s.restarts >= 1), None), timeout=20
        )
        assert status is not None, sup.snapshot()
        assert "stopped accepting" in status.message
    finally:
        supervisor_module.probe = original


def test_disabled_board_is_never_started(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port, enabled=False)
    sup = supervisor(cfg)
    time.sleep(0.4)
    assert state_of(sup) == "disabled"
    assert not probe("127.0.0.1", cfg.boards[0].port)


def test_occupied_port_fails_fast_instead_of_spinning(tmp_path, fake_tb, free_port, supervisor):
    port = free_port()
    with socket.socket() as squatter:
        squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", port))
        squatter.listen(1)

        sup = supervisor(build(tmp_path, fake_tb, free_port, port=port))
        assert wait_until(lambda: state_of(sup) == "failed"), sup.snapshot()
        status = sup.snapshot()[0]
        assert "already in use" in status.message
        assert status.restarts == 0  # no restart storm


def test_missing_logdir_is_reported(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port)
    (tmp_path / "runs").rmdir()
    sup = supervisor(cfg)
    assert wait_until(lambda: state_of(sup) == "failed"), sup.snapshot()
    assert "logdir does not exist" in sup.snapshot()[0].message
    retry = sup.snapshot()[0].next_attempt
    assert retry is not None and 0 < retry - time.time() <= 30


def test_reload_applies_registry_changes(tmp_path, fake_tb, free_port, supervisor):
    cfg = build(tmp_path, fake_tb, free_port)
    sup = supervisor(cfg)
    assert wait_until(lambda: state_of(sup) == "running")

    second = BoardSpec(
        name="second",
        port=free_port(),
        logdir=tmp_path / "runs",
        command=tuple(fake_tb),
    )
    sup.reload(Config(server=cfg.server, boards=(second,), path=cfg.path))

    assert wait_until(lambda: state_of(sup, "second") == "running", timeout=20), sup.snapshot()
    assert [status.name for status in sup.snapshot()] == ["second"]
    assert wait_until(lambda: not probe("127.0.0.1", cfg.boards[0].port))


def test_subscribers_receive_snapshots(tmp_path, fake_tb, free_port, supervisor):
    sup = supervisor(build(tmp_path, fake_tb, free_port))
    channel = sup.subscribe()
    payloads = [channel.get(timeout=15) for _ in range(2)]
    assert all('"boards"' in payload for payload in payloads)
    sup.unsubscribe(channel)


def test_procstats_sees_our_own_group():
    import os

    sample = procstats.sample([os.getpgrp()])
    assert sample[os.getpgrp()].rss_bytes > 0
    assert sample[os.getpgrp()].processes >= 1
    assert procstats.sample([]) == {}


def test_raise_file_limit_lifts_the_soft_limit(monkeypatch):
    """A board needs one descriptor per event file; the usual 1024 is not enough."""
    import resource

    from tensorwatch.supervisor import raise_file_limit

    limits = {"value": (1024, 1_048_576)}
    monkeypatch.setattr(resource, "getrlimit", lambda which: limits["value"])
    monkeypatch.setattr(
        resource, "setrlimit", lambda which, pair: limits.__setitem__("value", pair)
    )

    assert raise_file_limit(65536) == (65536, 1_048_576)
    assert limits["value"] == (65536, 1_048_576)

    limits["value"] = (2048, 4096)
    assert raise_file_limit(65536) == (4096, 4096)  # never above the hard limit
    limits["value"] = (131072, 1_048_576)
    assert raise_file_limit(65536) == (131072, 1_048_576)  # never lowered


def test_a_deferred_manager_starts_no_boards_for_the_queue_page(tmp_path, fake_tb, free_port, home):
    sup = Supervisor(build(tmp_path, fake_tb, free_port, autostart="always"), defer_boards=True)
    sup.start()
    try:
        sup.touch(boards=False)
        time.sleep(0.5)
        assert state_of(sup) == "stopped"
        sup.touch()
        assert wait_until(lambda: state_of(sup) == "running")
        sup.touch(boards=False)  # nor does it take them away again
        time.sleep(0.3)
        assert state_of(sup) == "running"
    finally:
        sup.shutdown()


def test_board_traffic_starts_boards_without_keeping_the_manager_up(tmp_path, fake_tb, free_port, home):
    sup = Supervisor(build(tmp_path, fake_tb, free_port, autostart="always"), defer_boards=True)
    sup._last_seen = time.monotonic() - 50
    sup.start()
    try:
        sup.want_boards()
        assert wait_until(lambda: state_of(sup) == "running")
        assert sup.idle_for() >= 50
    finally:
        sup.shutdown()


def test_only_windows_with_boards_ask_remotes_for_theirs(tmp_path):
    sup = Supervisor(Config(server=ServerSpec(), boards=(), path=tmp_path / "config.toml"))
    page = sup.subscribe(queue_only=True)
    sup.touch(boards=False)
    sup.touch(peer=True)
    assert sup.window_idle_for() == 0 and sup.board_window_idle_for() == float("inf")
    sup.unsubscribe(page)
    sup.unsubscribe(sup.subscribe(peer=True))
    assert sup.board_window_idle_for() == float("inf")
    dashboard = sup.subscribe()
    assert sup.board_window_idle_for() == 0
    sup.unsubscribe(dashboard)
    assert sup.board_window_idle_for() < 1


def test_a_stream_that_fell_behind_still_ends_on_the_newest_state(tmp_path):
    source = {"slots": 0}
    sup = Supervisor(Config(server=ServerSpec(), boards=(), path=tmp_path / "config.toml"),
                     queue_source=lambda: QueueSnapshot(connected=True, active_leases=source["slots"]))
    streams = [sup.subscribe(queue_only=True), sup.subscribe()]
    for source["slots"] in range(1, 100):
        sup.publish()
    for stream in streams:
        frames = [json.loads(stream.get_nowait())["queue"]["active_leases"] for _ in range(stream.qsize())]
        assert frames == list(range(68, 100))


def test_the_queue_stream_only_carries_queue_changes(tmp_path):
    source = {"snapshot": QueueSnapshot(connected=True)}
    sup = Supervisor(Config(server=ServerSpec(), boards=(), path=tmp_path / "config.toml"),
                     queue_source=lambda: source["snapshot"])
    dashboard, page = sup.subscribe(), sup.subscribe(queue_only=True)
    assert "boards" in json.loads(dashboard.get_nowait())
    assert "boards" not in json.loads(page.get_nowait())

    sup.publish()
    page.get_nowait()  # the first push is not known to be old news
    sup.publish()
    assert dashboard.qsize() == 2 and page.empty()

    source["snapshot"] = QueueSnapshot(connected=True, paused=True)
    sup.publish()
    assert json.loads(page.get_nowait())["queue"]["paused"] is True

    # A second page opens on a state nobody pushed. Going back to the pushed
    # one is news to it.
    source["snapshot"] = QueueSnapshot(connected=True)
    late = sup.subscribe(queue_only=True)
    assert json.loads(late.get_nowait())["queue"]["paused"] is False
    source["snapshot"] = QueueSnapshot(connected=True, paused=True)
    sup.publish()
    assert json.loads(late.get_nowait())["queue"]["paused"] is True

    sup.unsubscribe(page), sup.unsubscribe(late)
    assert sup.watched
    sup.unsubscribe(dashboard)
    assert not sup.watched
