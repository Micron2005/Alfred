"""The brain hosts its own bus.

With `[bus] kind = "nats"` and a URL that points at this machine, the core
starts `nats-server` as a child process so the brain is the one thing a
worker needs to reach. No Pi, no separate service, nothing to remember to
start before Alfred.

    nats-server -js -sd ~/.alfred/nats -a 0.0.0.0 -p 4222

By default the bus stays on this machine: nats-server listens on 127.0.0.1
only and Alfred announces nothing on the LAN, so no other device can see it
or give him work. `[bus] network = true` binds 0.0.0.0 instead, which is
what lets the laptop in; the brain's own processes still talk to it over
127.0.0.1.

Under WSL the address we bind is the VM's private one; the URL we advertise
is the Windows host's, and reaching it depends on `alfred.wsl.bridge()`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
from pathlib import Path

from alfred import wsl
from alfred.bus.auth import ensure_token
from alfred.bus.nats_bus import host_port, is_local_host, reachable

log = logging.getLogger("alfred.bus")

DATA_DIR = Path("~/.alfred/nats").expanduser()
SEARCH_DIRS = [
    Path("~/.local/bin").expanduser(),
    Path("~/.alfred/bin").expanduser(),
    Path("/usr/local/bin"),
]
INSTALL_HINT = (
    "nats-server not found. Install it with `./install.sh` (downloads the single "
    "binary into ~/.local/bin), or from https://github.com/nats-io/nats-server/releases"
)

_child: subprocess.Popen | None = None
bus_open = False


def find_binary() -> str | None:
    found = shutil.which("nats-server")
    if found:
        return found
    for folder in SEARCH_DIRS:
        for name in ("nats-server", "nats-server.exe"):
            candidate = folder / name
            if candidate.is_file() and (
                candidate.suffix.lower() == ".exe"
                or os.access(candidate, os.X_OK)
            ):
                return str(candidate)
    return None


def lan_address() -> str:
    """The address other machines on the LAN should use for this one."""
    ip = wsl.wsl_ip()
    return ip if ip != "127.0.0.1" else socket.gethostbyname(socket.gethostname())


async def join_url(url: str) -> str:
    """The bus URL as seen from another machine: loopback swapped for the LAN
    IP -- the Windows host's when we live inside WSL."""
    host, port = host_port(url)
    if is_local_host(host):
        host = lan_address()
        if wsl.is_wsl():
            host = await wsl.windows_lan_ip() or host
    return f"nats://{host}:{port}"


async def _accepts_without_token(url: str) -> bool:
    try:
        import nats
        nc = await nats.connect(
            url, connect_timeout=1.0, allow_reconnect=False,
            max_reconnect_attempts=0)
    except Exception:
        return False
    try:
        await nc.close()
    except Exception:
        pass
    return True


def open_to_network(cfg: dict) -> bool:
    """Whether other machines may reach the bus we host. Off unless the
    config says `[bus] network = true`."""
    return cfg.get("bus", {}).get("network") is True


def should_host(cfg: dict) -> bool:
    bus = cfg.get("bus", {})
    if bus.get("kind") != "nats":
        return False
    serve = bus.get("serve")
    if serve is not None:
        return bool(serve)
    return is_local_host(host_port(bus.get("url", "nats://127.0.0.1:4222"))[0])


async def ensure_server(cfg: dict) -> str | None:
    """Make sure a bus is listening at cfg["bus"]["url"]; start one if this
    machine is supposed to host it. Returns the URL other machines should
    join with, or None when there is none to give: the bus is not ours to
    run, or it stays on this machine (`[bus] network` is not true)."""
    global _child, bus_open
    bus_open = False
    if not should_host(cfg):
        return None
    url = cfg["bus"].get("url", "nats://127.0.0.1:4222")
    _, port = host_port(url)
    token = ensure_token(cfg)
    network = open_to_network(cfg)

    if await reachable(url, timeout=1.0) is None:
        log.info("bus already listening at %s", url)
        bus_open = await _accepts_without_token(url)
        if bus_open:
            log.warning(
                "the bus has no password; stop that nats-server so Alfred "
                "can start his own with one"
            )
        return await join_url(url) if network else None

    binary = find_binary()
    if binary is None:
        raise RuntimeError(INSTALL_HINT)

    data_dir = Path(cfg["bus"].get("data_dir", str(DATA_DIR))).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "nats-server.log"
    conf_path = data_dir / "server.conf"
    fd = os.open(conf_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as conf_file:
        conf_file.write(
            "max_payload: 8388608\n"
            "authorization {\n"
            f"  token: {json.dumps(token)}\n"
            "}\n"
        )
    os.chmod(conf_path, 0o600)
    with open(log_path, "ab") as log_fh:   # the child keeps its own copy of the fd
        _child = subprocess.Popen(
            [binary, "-js", "-sd", str(data_dir),
             "-a", "0.0.0.0" if network else "127.0.0.1", "-p", str(port),
             "-c", str(conf_path)],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    log.info("started %s (pid %d, log %s)", binary, _child.pid, log_path)

    for _ in range(50):
        if _child.poll() is not None:
            raise RuntimeError(
                f"nats-server exited with code {_child.returncode}; see {log_path}"
            )
        if await reachable(url, timeout=0.5) is None:
            if not network:
                log.info("bus kept on this machine (127.0.0.1:%d); other machines "
                         "can't join until [bus] network = true", port)
                return None
            return await join_url(url)
        await asyncio.sleep(0.2)
    raise RuntimeError(f"nats-server started but {url} never answered; see {log_path}")


def stop_server() -> None:
    global _child
    if _child is not None and _child.poll() is None:
        _child.terminate()
        try:
            _child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _child.kill()
    _child = None
