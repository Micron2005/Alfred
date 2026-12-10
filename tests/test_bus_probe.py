import asyncio
import shutil
import socket
import subprocess
import time

import pytest

from alfred.bus import hosting


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(shutil.which("nats-server") is None, reason="needs nats-server")
def test_tokenless_probe_of_password_bus_returns_quickly(tmp_path):
    port = _free_port()
    conf = tmp_path / "server.conf"
    conf.write_text('authorization { token: "s3cret-token" }\n')
    proc = subprocess.Popen(
        ["nats-server", "-a", "127.0.0.1", "-p", str(port), "-c", str(conf)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        started = time.monotonic()
        accepted = asyncio.run(
            hosting._accepts_without_token(f"nats://127.0.0.1:{port}"))
        assert accepted is False
        assert time.monotonic() - started < 5
    finally:
        proc.terminate()
        proc.wait(timeout=5)
