"""The launcher behind the icons, and the server's clean-stop door."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import alfred_launch
import run_server


def fake_server(server_header: str, body: dict, status: int = 200):
    class Handler(BaseHTTPRequestHandler):
        def version_string(self):
            return server_header

        def do_GET(self):
            out = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


class ProbeTests(unittest.TestCase):
    def test_alfred_is_recognised_by_his_server_header(self):
        httpd, url = fake_server("Alfred/0.1", {"ok": True, "locked": True})
        try:
            self.assertEqual(alfred_launch.probe(url), "alfred")
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_another_program_on_the_port_is_not_alfred(self):
        httpd, url = fake_server("MicronOS/0.1", {"ok": True})
        try:
            self.assertEqual(alfred_launch.probe(url), "other")
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_nothing_listening(self):
        httpd, url = fake_server("x", {})
        httpd.shutdown(); httpd.server_close()
        self.assertEqual(alfred_launch.probe(url, timeout=1), "none")

    def test_start_reuses_a_running_alfred_and_starts_nothing(self):
        with patch.object(alfred_launch, "probe", return_value="alfred"), \
             patch.object(alfred_launch.subprocess, "Popen") as popen:
            url = alfred_launch.start(Path("cfg.toml"), 8720)
        self.assertEqual(url, "http://127.0.0.1:8720")
        popen.assert_not_called()

    def test_start_refuses_a_port_held_by_another_program(self):
        with patch.object(alfred_launch, "probe", return_value="other"), \
             patch.object(alfred_launch.subprocess, "Popen") as popen:
            with self.assertRaises(RuntimeError) as caught:
                alfred_launch.start(Path("cfg.toml"), 8720)
        self.assertIn("Something other than Alfred", str(caught.exception))
        popen.assert_not_called()

    def test_stop_leaves_another_program_alone(self):
        with patch.object(alfred_launch, "probe", return_value="other"), \
             patch.object(alfred_launch.urllib.request, "urlopen") as urlopen:
            self.assertIn("isn't Alfred", alfred_launch.stop(8720))
        urlopen.assert_not_called()


class ShortcutPlanTests(unittest.TestCase):
    folders = {"desktop": Path("D"), "start_menu": Path("S"), "startup": Path("U")}

    def test_icons_without_login(self):
        plan = alfred_launch.shortcut_plan(self.folders, False, "pythonw.exe", Path("a.py"))
        paths = [item["path"] for item in plan]
        self.assertEqual(paths, [Path("D/Alfred.lnk"), Path("S/Alfred.lnk"), Path("S/Stop Alfred.lnk")])
        self.assertTrue(all(item["target"] == "pythonw.exe" for item in plan))
        self.assertTrue(plan[2]["args"].endswith("--stop"))

    def test_login_entry_starts_him_without_a_window(self):
        plan = alfred_launch.shortcut_plan(self.folders, True, "pythonw.exe", Path("a.py"))
        self.assertEqual(plan[-1]["path"], Path("U/Alfred.lnk"))
        self.assertTrue(plan[-1]["args"].endswith("--background"))


class NoPasswordTests(unittest.TestCase):
    """No password: Alfred answers only this PC, and only his own page or a local program."""

    def refused(self, ip="127.0.0.1", host="127.0.0.1:8720", origin=None):
        return run_server.request_refusal(ip, host, origin, 8720)

    def test_his_own_page_and_local_programs_are_let_in(self):
        self.assertIsNone(self.refused())                                    # launcher, check script
        self.assertIsNone(self.refused(origin="http://127.0.0.1:8720"))      # his window
        self.assertIsNone(self.refused(host="localhost:8720", origin="http://localhost:8720"))
        self.assertIsNone(self.refused(ip="::1", host="[::1]:8720"))
        self.assertIsNone(self.refused(host=None))                           # old HTTP/1.0 client

    def test_other_websites_are_refused(self):
        self.assertIn("other websites", self.refused(origin="https://evil.example"))
        self.assertIn("other websites", self.refused(origin="null"))         # sandboxed page or file
        self.assertIn("other websites", self.refused(origin="http://127.0.0.1:8710"))  # another local app

    def test_dns_rebinding_is_refused(self):
        # A website that points its own name at 127.0.0.1 still sends its own Host.
        self.assertIn("wrong address", self.refused(host="evil.example:8720"))

    def test_other_machines_are_refused(self):
        self.assertIn("only answers this PC", self.refused(ip="192.168.1.20"))

    def test_no_password_code_is_left(self):
        source = Path(run_server.__file__).read_text(encoding="utf-8")
        page = Path(run_server.PANEL).read_text(encoding="utf-8")
        for gone in ("shell_lock", "/api/login", "/api/logout", "/api/setlock"):
            self.assertNotIn(gone, source, gone)
            self.assertNotIn(gone, page, gone)
        self.assertNotIn('id="login"', page)
        self.assertFalse((Path(run_server.__file__).parent / "alfred" / "shell_lock.py").exists())


class ShutdownDoorTests(unittest.TestCase):
    def test_only_this_pc_with_the_right_code(self):
        allowed = run_server.shutdown_allowed
        self.assertTrue(allowed("127.0.0.1", "code", "code"))
        self.assertTrue(allowed("::1", "code", "code"))
        self.assertFalse(allowed("192.168.1.20", "code", "code"))  # another machine
        self.assertFalse(allowed("127.0.0.1", "guess", "code"))     # wrong code
        self.assertFalse(allowed("127.0.0.1", None, "code"))        # a web page can't send it
        self.assertFalse(allowed("127.0.0.1", "code", None))        # no code written yet


if __name__ == "__main__":
    unittest.main()
