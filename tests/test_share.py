"""`tensorwatch share`, against a stand-in for the tailscale command."""

from __future__ import annotations

import json
import sys

import pytest

from tensorwatch import cli, config, share
from tensorwatch.config import ShareSpec

HOST = "box.example.ts.net"
#: Keeps its serve config in a file, in the shape Tailscale 1.104 prints it.
FAKE = '''#!{python}
import json, os, pathlib, sys
store = pathlib.Path({store!r})
data = json.loads(store.read_text())
args = sys.argv[1:]
data["calls"].append(args)
if args == ["status", "--json"]:
    print(json.dumps(data["status"]))
elif args == ["serve", "status", "--json"]:
    print(json.dumps(data["serve"]))
elif data.get("fail") and data.get("fail_on", "serve") in args:
    store.write_text(json.dumps(data))
    sys.exit(data["fail"])
else:
    flag = next(a for a in args if a.startswith(("--http=", "--https=")))
    scheme, port = flag[2:].split("=")
    address = "{host}:" + port
    if args[-1] == "off":
        data["serve"].get("TCP", {{}}).pop(port)
        data["serve"].get("Web", {{}}).pop(address)
    else:
        data["serve"].setdefault("TCP", {{}})[port] = {{scheme.upper(): True}}
        data["serve"].setdefault("Web", {{}})[address] = {{"Handlers": {{"/": {{"Proxy": args[-1]}}}}}}
store.write_text(json.dumps(data))
'''


class Tailscale:
    def __init__(self, path):
        self.path = path
        self.write(calls=[], serve={}, status={
            "BackendState": "Running", "CertDomains": [HOST],
            "Self": {"DNSName": f"{HOST}.", "UserID": 7},
            "User": {"7": {"LoginName": "me@example.com"}},
        })

    def read(self) -> dict:
        return json.loads(self.path.read_text())

    def write(self, **changes) -> None:
        data = self.read() if self.path.exists() else {}
        self.path.write_text(json.dumps({**data, **changes}))

    def changes(self) -> list[list[str]]:
        """The calls that would have changed Tailscale."""
        return [call for call in self.read()["calls"] if "status" not in call]


@pytest.fixture
def tailscale(home, tmp_path, monkeypatch):
    store = tmp_path / "tailscale.json"
    fake = Tailscale(store)
    binary = tmp_path / "bin" / "tailscale"
    binary.parent.mkdir()
    binary.write_text(FAKE.format(python=sys.executable, store=str(store), host=HOST))
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary.parent))
    monkeypatch.setattr(cli, "_notify_reload", lambda cfg: True)
    monkeypatch.setattr(cli, "_manager_up", lambda cfg: True)
    return fake


def test_share_publishes_the_page_for_the_owner(tailscale, capsys):
    assert cli.main(["share"]) == 0
    assert config.load().share == ShareSpec(url=f"https://{HOST}", users=("me@example.com",))
    assert tailscale.changes() == [["serve", "--bg", "--https=443", "http://127.0.0.1:6005"]]
    out = capsys.readouterr().out
    assert f"https://{HOST}/" in out and "me@example.com" in out

    # Again changes nothing; --user alone changes only who may in.
    assert cli.main(["share"]) == 0
    assert cli.main(["share", "--user", "a@example.com", "--user", "b@example.com"]) == 0
    assert len(tailscale.changes()) == 1
    assert config.load().share.users == ("a@example.com", "b@example.com")
    assert cli.main(["share"]) == 0
    assert config.load().share.users == ("a@example.com", "b@example.com")


def test_unshare_takes_it_all_back(tailscale):
    before = cli.registry.ensure(config.config_path())
    assert cli.main(["share", "--http", "--port", "8080"]) == 0
    assert config.load().share.url == f"http://{HOST}:8080"
    assert cli.main(["unshare"]) == 0
    assert tailscale.changes()[-1] == ["serve", "--http=8080", "--set-path=/", "off"]
    assert config.load().share is None
    assert cli.registry.read(config.config_path()).rstrip() == before.rstrip()
    assert cli.main(["unshare"]) == 0  # nothing left to do
    assert len(tailscale.changes()) == 2


def test_moving_the_page_stops_serving_the_old_address(tailscale):
    assert cli.main(["share"]) == 0
    assert cli.main(["share", "--port", "8443"]) == 0
    assert [call[-1] for call in tailscale.changes()] == [
        "http://127.0.0.1:6005", "http://127.0.0.1:6005", "off"]
    assert list(tailscale.read()["serve"]["Web"]) == [f"{HOST}:8443"]


@pytest.mark.parametrize("serve", [
    {"TCP": {"443": {"HTTPS": True}}, "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}},
    {"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}},
    {"TCP": {"443": {"HTTPS": True}},
     "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:6005"}, "/x": {"Path": "/srv"}}}}},
    {"TCP": {"443": {"HTTPS": True}},
     "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:6005"}}}}, "AllowFunnel": {f"{HOST}:443": True}},
    {"TCP": {"443": {"HTTP": True}}, "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:6005"}}}}},
])
def test_share_leaves_what_tailscale_already_serves_alone(tailscale, capsys, serve):
    tailscale.write(serve=serve)
    assert cli.main(["share"]) == 1
    assert "--port" in capsys.readouterr().err
    assert not tailscale.changes() and config.load().share is None


def test_the_page_stays_where_it_is_unless_told_to_move(tailscale):
    """Above all, changing who may in must not ask for a certificate: its log is public."""
    assert cli.main(["share", "--http", "--port", "8080"]) == 0
    assert cli.main(["share", "--user", "a@example.com"]) == 0
    assert config.load().share == ShareSpec(url=f"http://{HOST}:8080", users=("a@example.com",))
    assert len(tailscale.changes()) == 1
    assert cli.main(["share", "--https"]) == 0
    assert config.load().share.url == f"https://{HOST}"
    assert list(tailscale.read()["serve"]["TCP"]) == ["443"]


def test_http_and_https_trade_places_on_one_port(tailscale):
    assert cli.main(["share", "--port", "8443"]) == 0
    assert cli.main(["share", "--port", "8443", "--http"]) == 0
    assert config.load().share.url == f"http://{HOST}:8443"
    assert tailscale.read()["serve"]["TCP"] == {"8443": {"HTTP": True}}
    assert share.problem(config.load().share, 6005) is None

    # If the new one can't start, the old one comes back.
    tailscale.write(fail="no", fail_on="--https=8443")
    assert cli.main(["share", "--port", "8443", "--https"]) == 1
    assert config.load().share.url == f"http://{HOST}:8443"
    assert tailscale.read()["serve"]["TCP"] == {"8443": {"HTTP": True}}


def test_a_failed_share_keeps_what_the_registry_gained_meanwhile(tailscale, monkeypatch):
    path = config.config_path()

    def interrupted(spec, port):
        cli.registry.write_atomic(path, cli.registry.read(path) + '\n[[remote]]\nname = "gpu"\nssh = "gpu"\n')
        raise KeyboardInterrupt

    monkeypatch.setattr(share, "start", interrupted)
    assert cli.main(["share"]) != 0
    assert config.load().share is None
    assert [spec.name for spec in config.load().remotes] == ["gpu"]


def test_moving_answers_at_the_new_address_even_if_the_old_one_stays_up(tailscale, monkeypatch, capsys):
    assert cli.main(["share"]) == 0
    reloads = []
    monkeypatch.setattr(cli, "_notify_reload", lambda cfg: reloads.append(cfg.share.url) or True)
    tailscale.write(fail="busy", fail_on="off")
    assert cli.main(["share", "--port", "8443"]) == 0
    assert reloads == [f"https://{HOST}:8443"]
    assert "busy" in capsys.readouterr().err


def test_unshare_ends_access_even_when_tailscale_fails(tailscale, monkeypatch, capsys):
    assert cli.main(["share"]) == 0
    reloads = []
    monkeypatch.setattr(cli, "_notify_reload", lambda cfg: reloads.append(cfg.share) or True)
    tailscale.write(fail="busy")
    assert cli.main(["unshare"]) == 1
    assert "busy" in capsys.readouterr().err
    assert config.load().share is None and reloads == [None]


def test_unshare_points_out_a_forward_to_a_former_dashboard_port(tailscale, capsys):
    assert cli.main(["share"]) == 0
    path = config.config_path()
    cli.registry.write_atomic(path, cli.registry.set_table(cli.registry.read(path), "server", {"port": 7005}))
    assert cli.main(["unshare"]) == 1
    err = capsys.readouterr().err
    assert "http://127.0.0.1:6005" in err and "tailscale serve --https=443 off" in err
    assert config.load().share is None


def test_unshare_says_when_the_manager_did_not_hear_of_it(tailscale, monkeypatch, capsys):
    assert cli.main(["share"]) == 0
    monkeypatch.setattr(cli, "_notify_reload", lambda cfg: False)
    assert cli.main(["unshare"]) == 1
    assert "restart" in capsys.readouterr().err


def test_a_failed_share_leaves_the_registry_as_it_was(tailscale, capsys):
    tailscale.write(fail="access denied: serve config denied")
    assert cli.main(["share"]) == 1
    assert "access denied" in capsys.readouterr().err
    assert config.load().share is None


@pytest.mark.parametrize("change, needle", [
    ({"BackendState": "Stopped"}, "tailscale up"),
    ({"CertDomains": None}, "--http"),
    ({"Self": {"DNSName": "", "UserID": 7}}, "MagicDNS"),
    ({"Self": {"DNSName": HOST, "UserID": 7, "Tags": ["tag:gpu"]}}, "--user"),
])
def test_share_says_what_is_missing(tailscale, capsys, change, needle):
    tailscale.write(status={**tailscale.read()["status"], **change})
    assert cli.main(["share"]) == 1
    assert needle in capsys.readouterr().err
    assert not tailscale.changes()


def test_share_without_tailscale(tailscale, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cli.main(["share"]) == 1
    assert "not installed" in capsys.readouterr().err


def test_doctor_reports_a_share_tailscale_does_not_serve(tailscale, capsys):
    assert cli.main(["share"]) == 0
    assert cli.main(["doctor"]) == 0
    tailscale.write(serve={})
    assert cli.main(["doctor"]) == 1
    assert "does not serve" in capsys.readouterr().out
    assert share.problem(config.load().share, 6005)
