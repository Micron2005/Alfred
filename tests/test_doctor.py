"""Startup reliability: the doctor check, the default port, and Ollama
answering (or not) within a few seconds instead of hanging."""

import asyncio
import json
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import run_server
from alfred import doctor, llm


def fake_ollama(models, generate_reply="hello"):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"models": [{"name": m} for m in models]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.dumps({"response": generate_reply}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def silent_listener():
    """Accepts connections and never answers: the hung-Ollama case."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock, f"http://127.0.0.1:{sock.getsockname()[1]}"


def cfg_for(url, model="llama3.1:8b-instruct-q4_K_M"):
    return {"core": {"provider": "ollama", "ollama_url": url, "model": model,
                     "ollama_check_timeout_s": 1},
            "worker": {"capabilities": []}, "sight": {"enabled": False}}


class PortTests(unittest.TestCase):
    def test_default_port_is_off_the_micronos_shell(self):
        self.assertEqual(run_server.parse_args([]).port, 8720)
        self.assertNotEqual(run_server.DEFAULT_PORT, 8710)

    def test_micronos_shell_is_not_served(self):
        # Alfred serves only his own panel; the shell, its apps, app data and
        # wallpaper belong to MicronOS's own server.
        from pathlib import Path
        for name in ("SHELL", "APPS_DIR", "APPDATA_DIR", "WALLPAPER"):
            self.assertFalse(hasattr(run_server, name), name)
        source = Path(run_server.__file__).read_text(encoding="utf-8")
        for route in ('"/api/apps"', '"/apps/"', '"/api/appdata/"',
                      '"/wallpaper"', '"/api/wallpaper"'):
            self.assertNotIn(route, source, route)

    def test_port_stays_configurable(self):
        self.assertEqual(run_server.parse_args(["--port", "8730"]).port, 8730)

    def test_taken_port_fails_plainly(self):
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        try:
            check = doctor.check_port("127.0.0.1", holder.getsockname()[1])
        finally:
            holder.close()
        self.assertEqual(check.status, doctor.FAIL)
        self.assertIn("already in use", check.detail)
        self.assertEqual(doctor.blocking([check]), [check])

    def test_free_port_is_ok(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        self.assertEqual(doctor.check_port("127.0.0.1", port).status, doctor.OK)

    def test_start_scripts_use_the_new_port(self):
        for name in ("start.bat", "start.sh"):
            with open(name, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("8720", text, name)


class OllamaTimeoutTests(unittest.TestCase):
    def setUp(self):
        llm._ready.clear()

    def test_hung_ollama_fails_fast_with_its_address(self):
        sock, url = silent_listener()
        try:
            began = time.monotonic()
            with self.assertRaises(llm.ModelUnavailable) as caught:
                asyncio.run(llm.complete("hi", cfg_for(url), timeout=300))
            elapsed = time.monotonic() - began
        finally:
            sock.close()
        self.assertLess(elapsed, 10)
        self.assertIn(f"Ollama isn't answering at {url}", str(caught.exception))

    def test_stopped_ollama_fails_plainly(self):
        sock, url = silent_listener()
        sock.close()  # nothing listening now
        with self.assertRaises(llm.ModelUnavailable) as caught:
            asyncio.run(llm.complete("hi", cfg_for(url)))
        self.assertIn("Ollama isn't answering at", str(caught.exception))

    def test_missing_model_names_installed_ones_and_does_not_pull(self):
        server, url = fake_ollama(["llama3.1:8b-instruct-q4_K_M", "moondream:latest"])
        try:
            with self.assertRaises(llm.ModelUnavailable) as caught:
                asyncio.run(llm.complete("hi", cfg_for(url, model="qwen2.5:7b")))
        finally:
            server.shutdown()
        message = str(caught.exception)
        self.assertIn("'qwen2.5:7b' isn't installed", message)
        self.assertIn("llama3.1:8b-instruct-q4_K_M", message)

    def test_installed_model_gets_a_real_reply(self):
        server, url = fake_ollama(["llama3.1:8b-instruct-q4_K_M"], "Evening.")
        try:
            reply = asyncio.run(llm.complete("hi", cfg_for(url)))
        finally:
            server.shutdown()
        self.assertEqual(reply, "Evening.")

    def test_latest_tag_matches_bare_name(self):
        self.assertTrue(llm.has_model(["llama3.2-vision:latest"], "llama3.2-vision"))
        self.assertFalse(llm.has_model(["llama3.2-vision:latest"], "llava:7b"))


class DoctorTests(unittest.TestCase):
    def test_reports_reachable_ollama_and_installed_model(self):
        server, url = fake_ollama(["llama3.1:8b-instruct-q4_K_M"])
        try:
            checks = doctor.check_ollama(cfg_for(url), timeout=1)
        finally:
            server.shutdown()
        by_name = {c.name: c for c in checks}
        self.assertEqual(by_name["ollama"].status, doctor.OK)
        self.assertEqual(by_name["model"].status, doctor.OK)

    def test_reports_unreachable_ollama(self):
        sock, url = silent_listener()
        try:
            checks = doctor.check_ollama(cfg_for(url), timeout=1)
        finally:
            sock.close()
        self.assertEqual(checks[0].status, doctor.FAIL)
        self.assertIn(url, checks[0].detail)
        self.assertEqual(doctor.blocking(checks), [])  # Alfred still starts

    def test_reports_missing_model(self):
        server, url = fake_ollama(["moondream:latest"])
        try:
            checks = doctor.check_ollama(cfg_for(url, "qwen2.5:7b"), timeout=1)
        finally:
            server.shutdown()
        model = [c for c in checks if c.name == "model"][0]
        self.assertEqual(model.status, doctor.FAIL)
        self.assertIn("ollama pull qwen2.5:7b", model.detail)

    def test_vision_model_only_checked_when_used(self):
        server, url = fake_ollama(["llama3.1:8b-instruct-q4_K_M"])
        cfg = cfg_for(url)
        cfg["core"]["vision_model"] = "llava:7b"
        try:
            quiet = doctor.check_ollama(cfg, timeout=1)
            cfg["sight"]["enabled"] = True
            used = doctor.check_ollama(cfg, timeout=1)
        finally:
            server.shutdown()
        self.assertNotIn("vision_model", [c.name for c in quiet])
        vision = [c for c in used if c.name == "vision_model"][0]
        self.assertEqual(vision.status, doctor.WARN)

    def test_two_different_ollamas_on_loopback_are_flagged(self):
        server, url = fake_ollama(["llama3.1:8b-instruct-q4_K_M"])
        other = url.replace("127.0.0.1", "[::1]")
        real = llm.ollama_models

        def fake_models(base, timeout=1):
            if base == other:
                return ["llava:7b"]
            return real(base, timeout)

        try:
            with patch.object(llm, "ollama_models", side_effect=fake_models):
                checks = doctor.check_ollama(cfg_for(url), timeout=1)
        finally:
            server.shutdown()
        warning = [c for c in checks if c.status == doctor.WARN and c.name == "ollama"]
        self.assertEqual(len(warning), 1)
        self.assertIn("llava:7b", warning[0].detail)

    def test_audio_devices_reported(self):
        checks = doctor.check_audio(devices=(["Mic"], []))
        self.assertEqual([c.status for c in checks], [doctor.OK, doctor.WARN])
        self.assertEqual(doctor.check_audio(devices=None)[0].name in
                         ("microphone", "audio"), True)

    def test_optional_packages_listed(self):
        names = [c.name for c in doctor.check_packages()]
        self.assertEqual(
            names, ["faster-whisper", "piper-tts", "pywebview", "cryptography"])

    def test_report_is_plain_text(self):
        text = doctor.report([doctor.Check("port", doctor.OK, "127.0.0.1:8720 is free")])
        self.assertIn("[ ok ] port: 127.0.0.1:8720 is free", text)


if __name__ == "__main__":
    unittest.main()


class ReplOllamaDownTests(unittest.TestCase):
    """The terminal REPL says why the model can't answer instead of crashing."""

    def test_model_unavailable_becomes_a_plain_reply(self):
        import run_core

        class DownAlfred:
            async def converse(self, message, project_id=None):
                raise llm.ModelUnavailable("Ollama isn't answering at http://[::1]:11999")

        reply = asyncio.run(run_core.reply_to(DownAlfred(), "are you up?", None))
        self.assertIn("I can't answer right now", reply)
        self.assertIn("Ollama isn't answering", reply)

    def test_normal_reply_passes_through(self):
        import run_core

        class UpAlfred:
            async def converse(self, message, project_id=None):
                return "I'm up."

        self.assertEqual(asyncio.run(run_core.reply_to(UpAlfred(), "hi", None)), "I'm up.")
