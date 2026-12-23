"""Publishing the queue page on the tailnet with ``tailscale serve``.

TensorWatch keeps listening on loopback. ``tailscaled`` accepts the tailnet's
connections, checks who is connecting, and forwards the request with the user's
login in a header it does not let clients set. ``[share]`` in the registry says
which address that is and which logins may in; :mod:`tensorwatch.httpd` refuses
the rest, and serves only the queue there.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Mapping

from .config import ShareSpec

TIMEOUT = 30.0


class ShareError(Exception):
    """Tailscale is missing, not ready, or already serves something there."""


@dataclass(frozen=True, slots=True)
class Node:
    """This machine on its tailnet."""

    host: str
    #: The owner's login; empty for a tagged machine, which has no owner.
    login: str
    #: Whether the tailnet issues HTTPS certificates.
    https: bool


def _run(*args: str) -> str:
    binary = shutil.which("tailscale")
    if binary is None:
        raise ShareError("tailscale is not installed; see https://tailscale.com/download")
    try:
        done = subprocess.run(
            [binary, *args], capture_output=True, text=True, timeout=TIMEOUT, check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        # Without HTTPS or Serve enabled, `serve` prints a link and waits.
        said = exc.stdout or b""
        said = said.decode(errors="replace") if isinstance(said, bytes) else said
        raise ShareError(f"`tailscale {args[0]}` did not finish. {' '.join(said.split())}".strip()) from exc
    if done.returncode:
        detail = " ".join((done.stderr or done.stdout).split()) or f"exit code {done.returncode}"
        raise ShareError(f"`tailscale {' '.join(args)}` failed: {detail}")
    return done.stdout


def _json(*args: str) -> dict[str, Any]:
    try:
        value = json.loads(_run(*args) or "{}")
    except ValueError as exc:
        raise ShareError(f"`tailscale {' '.join(args)}` sent no JSON: {exc}") from exc
    return value if isinstance(value, dict) else {}


def node() -> Node:
    status = _json("status", "--json")
    if status.get("BackendState") != "Running":
        raise ShareError("this machine is not connected to a tailnet; run `tailscale up`")
    me = status.get("Self") or {}
    host = str(me.get("DNSName") or "").rstrip(".").lower()
    if not host:
        raise ShareError("this machine has no tailnet name; enable MagicDNS in the Tailscale admin console")
    users = status.get("User") or {}
    owner = {} if me.get("Tags") else users.get(str(me.get("UserID"))) or {}
    return Node(host=host, login=str(owner.get("LoginName") or ""), https=bool(status.get("CertDomains")))


def _target(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _served(config: Mapping[str, Any], spec: ShareSpec) -> str | None:
    """Where Tailscale forwards the page's address; None if its port is unused,
    empty if anything but one plain forward in the page's scheme is there."""
    host, port = spec.address
    listener = (config.get("TCP") or {}).get(str(port))
    web = (config.get("Web") or {}).get(f"{host}:{port}")
    if listener is None and web is None:
        return None
    handlers = (web or {}).get("Handlers") or {}
    if not (listener or {}).get(spec.scheme.upper()) or set(handlers) != {"/"}:
        return ""
    return str(handlers["/"].get("Proxy") or "")


def _taken(spec: ShareSpec, target: str) -> str:
    return f"Tailscale already serves something else at {spec.url}" + (f" ({target})" if target else "")


def problem(spec: ShareSpec, dashboard_port: int) -> str | None:
    """What keeps Tailscale from forwarding the page here, if anything."""
    config = _json("serve", "status", "--json")
    target = _served(config, spec)
    if target is None:
        return f"Tailscale does not serve {spec.url}; run `tensorwatch share`"
    if target != _target(dashboard_port):
        return _taken(spec, target)
    host, port = spec.address
    if (config.get("AllowFunnel") or {}).get(f"{host}:{port}"):
        return f"Tailscale Funnel exposes {spec.url} to the internet; turn it off"
    return None


def start(spec: ShareSpec, dashboard_port: int) -> None:
    """Have Tailscale forward the page's address here, unless something else is there."""
    if _served(_json("serve", "status", "--json"), spec) is not None:
        found = problem(spec, dashboard_port)
        if found:
            raise ShareError(f"{found}; pick another port with --port")
        return
    _run("serve", "--bg", _flag(spec), _target(dashboard_port))


def stop(spec: ShareSpec, dashboard_port: int) -> bool:
    """Stop forwarding; False when Tailscale served nothing there.

    What it serves instead of the page is left alone. That can be the page too,
    forwarded to the port the dashboard had before it was changed, which only
    the user can tell.
    """
    target = _served(_json("serve", "status", "--json"), spec)
    if target is None:
        return False
    if target != _target(dashboard_port):
        raise ShareError(f"{_taken(spec, target)}. If you don't need it, "
                         f"`tailscale serve {_flag(spec)} off` takes it down")
    _run("serve", _flag(spec), "--set-path=/", "off")
    return True


def _flag(spec: ShareSpec) -> str:
    return f"--{spec.scheme}={spec.address[1]}"
