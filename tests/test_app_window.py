import asyncio
import unittest
from unittest.mock import call, patch

import run_server


class AppWindowTests(unittest.TestCase):
    def test_window_flag_parses(self):
        self.assertTrue(run_server.parse_args(["--window"]).window)
        self.assertTrue(run_server.parse_args(["--open"]).open)

    def test_pywebview_is_preferred_when_importable(self):
        with (
            patch("run_server._import_webview", return_value=object()),
            patch("run_server.shutil.which") as which,
        ):
            self.assertEqual(
                run_server.pick_window_launcher(), ("pywebview", None))

        which.assert_not_called()

    def test_missing_pywebview_uses_msedge_app_mode(self):
        def which(name):
            return "/opt/edge/msedge" if name == "msedge" else None

        with (
            patch("run_server._import_webview", return_value=None),
            patch("run_server.shutil.which", side_effect=which) as find,
        ):
            self.assertEqual(
                run_server.pick_window_launcher(),
                ("/opt/edge/msedge", ["--app="]),
            )

        self.assertEqual(find.call_args_list, [call("msedge")])

    def test_missing_pywebview_uses_chromium_app_mode_on_linux(self):
        def which(name):
            return "/usr/bin/chromium" if name == "chromium" else None

        with (
            patch("run_server._import_webview", return_value=None),
            patch("run_server.sys.platform", "linux"),
            patch("run_server.shutil.which", side_effect=which),
        ):
            self.assertEqual(
                run_server.pick_window_launcher(),
                ("/usr/bin/chromium", ["--app="]),
            )

    def test_missing_app_browser_uses_default_browser(self):
        with (
            patch("run_server._import_webview", return_value=None),
            patch("run_server.sys.platform", "linux"),
            patch("run_server.shutil.which", return_value=None),
            patch("run_server.Path.is_file", return_value=False),
        ):
            self.assertEqual(
                run_server.pick_window_launcher(), ("browser", None))

    def test_closing_window_sets_server_stop_event(self):
        loop = asyncio.new_event_loop()
        stop = asyncio.Event()
        try:
            run_server.window_close_callback(loop, stop)()
            loop.run_until_complete(asyncio.sleep(0))
            self.assertTrue(stop.is_set())
        finally:
            loop.close()


if __name__ == "__main__":
    unittest.main()
