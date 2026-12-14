import asyncio
import json
import os
import stat
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, Mock, patch

import nats

from alfred.bus import build_bus
from alfred.bus import hosting
from alfred.bus.auth import ensure_token, load_token, token_path
from alfred.bus.discovery import beacon
from alfred.bus.nats_bus import BusUnreachable, NatsBus
import run_node
import run_server
import run_worker

TEST_TOKEN = "machine-network-test-token"


class BusTokenTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.cfg = {"bus": {"token_file": str(self.base / "bus_token")}}

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_environment_token_precedes_file_and_generated_token_is_private(self):
        path = token_path(self.cfg)
        path.write_text(" file-token \n", encoding="utf-8")
        with patch.dict(os.environ, {"ALFRED_BUS_TOKEN": "env-token"}):
            self.assertEqual(load_token(self.cfg), "env-token")

        with patch.dict(os.environ, {"ALFRED_BUS_TOKEN": ""}):
            self.assertEqual(load_token(self.cfg), "file-token")
            self.assertEqual(ensure_token(self.cfg), "file-token")

        path.unlink()
        with patch.dict(os.environ, {"ALFRED_BUS_TOKEN": ""}):
            token = ensure_token(self.cfg)
            self.assertTrue(token)
            self.assertEqual(ensure_token(self.cfg), token)
        self.assertEqual(path.read_text(encoding="utf-8"), token)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_build_bus_loads_the_machine_token(self):
        path = token_path(self.cfg)
        path.write_text(TEST_TOKEN, encoding="utf-8")
        with patch.dict(os.environ, {"ALFRED_BUS_TOKEN": ""}):
            bus = build_bus({
                "bus": {
                    "kind": "nats", "url": "nats://127.0.0.1:4222",
                    "token_file": str(path),
                },
            })
        self.assertIsInstance(bus, NatsBus)
        self.assertEqual(bus.token, TEST_TOKEN)


class HostedBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_config_is_private_and_token_is_not_in_argv(self):
        data_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(data_dir))
        process = Mock(pid=42)
        process.poll.return_value = None
        cfg = {
            "bus": {
                "kind": "nats", "serve": True, "network": True,
                "url": "nats://127.0.0.1:4222",
                "data_dir": str(data_dir),
            },
        }
        with (
            patch.object(hosting, "_child", None),
            patch.object(hosting, "bus_open", False),
            patch.object(hosting, "find_binary", return_value="/test/nats-server"),
            patch.object(hosting, "ensure_token", return_value=TEST_TOKEN),
            patch.object(
                hosting, "reachable", new_callable=AsyncMock,
                side_effect=["connection refused", None],
            ),
            patch.object(hosting, "join_url", new_callable=AsyncMock,
                         return_value="nats://192.168.1.5:4222"),
            patch.object(hosting.subprocess, "Popen", return_value=process) as popen,
        ):
            result = await hosting.ensure_server(cfg)

            self.assertEqual(result, "nats://192.168.1.5:4222")
            argv = popen.call_args.args[0]
            self.assertIn("-c", argv)
            conf_path = Path(argv[argv.index("-c") + 1])
            self.assertEqual(conf_path, data_dir / "server.conf")
            self.assertNotIn(TEST_TOKEN, " ".join(argv))
            server_conf = conf_path.read_text(encoding="utf-8")
            self.assertIn(TEST_TOKEN, server_conf)
            self.assertIn("max_payload: 8388608", server_conf)
            self.assertEqual(stat.S_IMODE(conf_path.stat().st_mode), 0o600)

    async def _start(self, bus_cfg: dict):
        """ensure_server with nats-server faked: returns (result, argv)."""
        data_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(data_dir))
        process = Mock(pid=42)
        process.poll.return_value = None
        cfg = {"bus": {"kind": "nats", "url": "nats://127.0.0.1:4222",
                       "data_dir": str(data_dir), **bus_cfg}}
        with (
            patch.object(hosting, "_child", None),
            patch.object(hosting, "bus_open", False),
            patch.object(hosting, "find_binary", return_value="/test/nats-server"),
            patch.object(hosting, "ensure_token", return_value=TEST_TOKEN),
            patch.object(hosting, "reachable", new_callable=AsyncMock,
                         side_effect=["connection refused", None]),
            patch.object(hosting, "join_url", new_callable=AsyncMock,
                         return_value="nats://192.168.1.5:4222"),
            patch.object(hosting.subprocess, "Popen", return_value=process) as popen,
        ):
            result = await hosting.ensure_server(cfg)
        return result, popen.call_args.args[0]

    async def test_bus_stays_on_this_machine_by_default(self):
        result, argv = await self._start({})
        self.assertEqual(argv[argv.index("-a") + 1], "127.0.0.1")
        self.assertNotIn("0.0.0.0", argv)
        self.assertIsNone(result, "no join address means no LAN beacon")

    async def test_network_true_opens_the_bus_to_other_machines(self):
        result, argv = await self._start({"network": True})
        self.assertEqual(argv[argv.index("-a") + 1], "0.0.0.0")
        self.assertEqual(result, "nats://192.168.1.5:4222")

    async def test_only_a_real_true_opens_the_bus(self):
        for value in ("true", "yes", 1):
            result, argv = await self._start({"network": value})
            self.assertEqual(argv[argv.index("-a") + 1], "127.0.0.1", value)
            self.assertIsNone(result, value)

    async def test_an_already_running_bus_is_not_announced_unless_opened(self):
        cfg = {"bus": {"kind": "nats", "serve": True, "url": "nats://127.0.0.1:4222"}}
        with (
            patch.object(hosting, "bus_open", False),
            patch.object(hosting, "ensure_token", return_value=TEST_TOKEN),
            patch.object(hosting, "reachable", new_callable=AsyncMock, return_value=None),
            patch.object(hosting, "_accepts_without_token",
                         new_callable=AsyncMock, return_value=False),
            patch.object(hosting, "join_url", new_callable=AsyncMock,
                         return_value="nats://192.168.1.5:4222"),
        ):
            self.assertIsNone(await hosting.ensure_server(cfg))
            cfg["bus"]["network"] = True
            self.assertEqual(await hosting.ensure_server(cfg), "nats://192.168.1.5:4222")

    async def test_existing_open_bus_is_flagged_and_warned_about(self):
        cfg = {
            "bus": {
                "kind": "nats", "serve": True,
                "url": "nats://127.0.0.1:4222",
            },
        }
        with (
            patch.object(hosting, "bus_open", False),
            patch.object(hosting, "ensure_token", return_value=TEST_TOKEN),
            patch.object(hosting, "reachable", new_callable=AsyncMock,
                         return_value=None),
            patch.object(hosting, "_accepts_without_token",
                         new_callable=AsyncMock, return_value=True) as probe,
            patch.object(hosting, "join_url", new_callable=AsyncMock,
                         return_value="nats://192.168.1.5:4222"),
            self.assertLogs("alfred.bus", level="WARNING") as logs,
        ):
            await hosting.ensure_server(cfg)
            was_open = hosting.bus_open

        self.assertEqual(probe.await_count, 1)
        self.assertTrue(was_open)
        self.assertIn("the bus has no password", logs.output[0])


class NatsAuthenticationTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def fake_client():
        js = SimpleNamespace(
            add_stream=AsyncMock(),
            create_key_value=AsyncMock(return_value=object()),
        )
        nc = SimpleNamespace(
            jetstream=Mock(return_value=js),
            subscribe=AsyncMock(),
        )
        return nc

    async def test_connect_passes_configured_token(self):
        nc = self.fake_client()
        with (
            patch("alfred.bus.nats_bus.reachable", new_callable=AsyncMock,
                  return_value=None),
            patch("nats.connect", new_callable=AsyncMock, return_value=nc) as connect,
        ):
            await NatsBus("nats://example:4222", token=TEST_TOKEN).connect()

        self.assertEqual(connect.await_args.kwargs["token"], TEST_TOKEN)

    async def test_authorization_failures_have_the_join_password_hint(self):
        errors = [
            nats.errors.AuthorizationError("Authorization Violation"),
            RuntimeError("Authorization Violation"),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with (
                    patch("alfred.bus.nats_bus.reachable",
                          new_callable=AsyncMock, return_value=None),
                    patch("nats.connect", new_callable=AsyncMock,
                          side_effect=error),
                ):
                    with self.assertRaises(BusUnreachable) as caught:
                        await NatsBus(
                            "nats://example:4222", token="wrong").connect()
                self.assertIn("the brain refused this machine", str(caught.exception))
                self.assertIn("Copy the join command from Alfred's page",
                              str(caught.exception))
                self.assertIn("~/.alfred/bus_token", str(caught.exception))


class WorkerTokenCLITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.token_file = Path(self.temp_dir.name) / "bus_token"
        self.cfg = {
            "bus": {
                "kind": "nats", "url": "nats://127.0.0.1:4222",
                "token_file": str(self.token_file),
            },
            "worker": {"id": "test-worker", "capabilities": []},
            "core": {},
        }

    async def asyncTearDown(self):
        self.temp_dir.cleanup()

    async def test_run_node_saves_command_line_token(self):
        with (
            patch("sys.argv", ["run_node.py", "--token", TEST_TOKEN]),
            patch.object(run_node, "load", return_value=self.cfg),
            patch.object(run_node, "resolve_url", new_callable=AsyncMock),
            patch.object(run_node, "WorkerRuntime") as runtime,
        ):
            runtime.return_value.run = AsyncMock()
            await run_node.main()
        self.assertEqual(self.token_file.read_text(encoding="utf-8"), TEST_TOKEN)

    async def test_run_node_hands_flag_is_carried_into_worker_config(self):
        with (
            patch("sys.argv", ["run_node.py", "--hands"]),
            patch.object(run_node, "load", return_value=self.cfg),
            patch.object(run_node, "resolve_url", new_callable=AsyncMock),
            patch.object(run_node, "WorkerRuntime") as runtime,
        ):
            runtime.return_value.run = AsyncMock()
            await run_node.main()
        self.assertTrue(self.cfg["worker"]["hands_opt_in"])

    async def test_run_worker_saves_command_line_token(self):
        with (
            patch("sys.argv", [
                "run_worker.py", "--config", "worker.toml",
                "--token", TEST_TOKEN,
            ]),
            patch.object(run_worker, "load", return_value=self.cfg),
            patch.object(run_worker, "resolve_url", new_callable=AsyncMock),
            patch.object(run_worker, "WorkerRuntime") as runtime,
        ):
            runtime.return_value.run = AsyncMock()
            await run_worker.main()
        self.assertEqual(self.token_file.read_text(encoding="utf-8"), TEST_TOKEN)

    async def test_run_worker_hands_flag_is_carried_into_worker_config(self):
        with (
            patch("sys.argv", [
                "run_worker.py", "--config", "worker.toml", "--hands",
            ]),
            patch.object(run_worker, "load", return_value=self.cfg),
            patch.object(run_worker, "resolve_url", new_callable=AsyncMock),
            patch.object(run_worker, "WorkerRuntime") as runtime,
        ):
            runtime.return_value.run = AsyncMock()
            await run_worker.main()
        self.assertTrue(self.cfg["worker"]["hands_opt_in"])


class BeaconTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_beacon_payload_never_contains_the_token(self):
        class FakeSocket:
            def __init__(self):
                self.payloads = []

            def setsockopt(self, *_args):
                pass

            def setblocking(self, _value):
                pass

            def sendto(self, payload, _address):
                self.payloads.append(payload)

            def close(self):
                pass

        fake_socket = FakeSocket()
        with (
            patch("alfred.bus.discovery.socket.socket", return_value=fake_socket),
            patch("alfred.bus.discovery.asyncio.sleep",
                  new_callable=AsyncMock, side_effect=asyncio.CancelledError),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await beacon("nats://192.168.1.5:4222")

        self.assertEqual(len(fake_socket.payloads), 1)
        self.assertNotIn(TEST_TOKEN.encode(), fake_socket.payloads[0])


class JoinStatusAccessTests(unittest.TestCase):
    def setUp(self):
        self.bridge = Mock()
        self.bridge.status.return_value = {
            "bus": {"kind": "nats", "join_token": TEST_TOKEN, "open": False},
        }
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(self.bridge))
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def get_status(self, *, origin=None):
        headers = {"Origin": origin} if origin else {}
        request = Request(self.url + "/api/status", headers=headers)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_another_website_never_gets_the_join_token(self):
        code, payload = self.get_status(origin="http://evil.example")
        self.assertEqual(code, 403)
        self.assertNotIn("join_token", payload)
        self.assertNotIn(TEST_TOKEN, json.dumps(payload))

    def test_his_own_page_and_local_programs_get_the_join_token(self):
        code, payload = self.get_status()
        self.assertEqual(code, 200)
        self.assertEqual(payload["bus"]["join_token"], TEST_TOKEN)

        code, payload = self.get_status(origin=self.url)
        self.assertEqual(code, 200)
        self.assertEqual(payload["bus"]["join_token"], TEST_TOKEN)
