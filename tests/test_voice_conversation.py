import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, Mock, patch

import run_server
from alfred.bus.local import LocalBus
from alfred.core.alfred import Alfred, VOICE_STYLE
from alfred.core.state import State
from alfred.speech_text import split_spoken


class SplitSpokenTests(unittest.TestCase):
    def test_split_spoken_separates_gist_from_detail(self):
        self.assertEqual(
            split_spoken("Short gist.\n---\nFull detail here."),
            ("Short gist.\n\nFull detail here.", "Short gist."),
        )

    def test_split_spoken_without_marker_keeps_reply(self):
        reply = "# Hello **there**."
        self.assertEqual(split_spoken(reply), (reply, "Hello there."))

    def test_split_spoken_ignores_marker_inside_fenced_code(self):
        reply = "A short reply.\n\n```yaml\nkey: value\n---\nother: value\n```"
        self.assertEqual(split_spoken(reply)[0], reply)

    def test_split_spoken_preserves_detail_indentation(self):
        reply = "Short gist.\n---\n\tFirst detail line\n  continuation"
        self.assertEqual(
            split_spoken(reply),
            ("Short gist.\n\n\tFirst detail line\n  continuation", "Short gist."),
        )

    def test_split_spoken_with_empty_head_limits_spoken_text(self):
        reply = "---\nFirst sentence. Second question? Third sentence!"
        self.assertEqual(
            split_spoken(reply),
            ("\n\nFirst sentence. Second question? Third sentence!",
             "First sentence. Second question?"),
        )


class VoiceConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "state.db")
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": self.db_path,
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "voice-test"},
            "sight": {"enabled": False},
        })
        self.project_id = self.core.state.create_project("Voice tests")

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def test_voice_style_is_appended_to_both_speak_prompt_branches(self):
        with (
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock) as complete,
            patch.object(self.core, "_learn_in_background"),
        ):
            complete.return_value = "Reply."
            await self.core.converse("Thanks!", self.project_id, via="voice")
            await self.core.converse("Thank you.", self.project_id, via="text")
            await self.core._speak("Question", "", "", ["Verified result"], via="voice")
            await self.core._speak("Question", "", "", ["Verified result"], via="text")

        prompts = [call.args[0] for call in complete.await_args_list]
        self.assertTrue(prompts[0].endswith(VOICE_STYLE))
        self.assertNotIn(VOICE_STYLE, prompts[1])
        self.assertTrue(prompts[2].endswith(VOICE_STYLE))
        self.assertNotIn(VOICE_STYLE, prompts[3])

    async def test_voice_and_typed_turns_share_project_history(self):
        with (
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock) as complete,
            patch.object(self.core, "_learn_in_background"),
        ):
            complete.side_effect = ["Spoken reply.", "Typed reply."]
            await self.core.converse("Thanks!", self.project_id, via="voice")
            await self.core.converse("Thank you.", self.project_id, via="text")

        self.assertEqual(
            self.core.state.recent_turns(self.project_id),
            [
                ("User", "Thanks!"),
                ("Alfred", "Spoken reply."),
                ("User", "Thank you."),
                ("Alfred", "Typed reply."),
            ],
        )
        self.assertEqual(
            [turn[3] for turn in self.core.state.recent_turns_at(self.project_id)],
            ["voice", None, None, None],
        )

    async def test_voice_reply_history_omits_separator_without_changing_return(self):
        reply = "Short gist.\n---\nFull detail."
        with (
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock) as complete,
            patch.object(self.core, "_learn_in_background"),
        ):
            complete.return_value = reply
            returned = await self.core.converse("Thanks!", self.project_id, via="voice")

        turns = self.core.state.recent_turns_at(self.project_id)
        self.assertEqual(returned, reply)
        self.assertEqual(
            [turn[1] for turn in turns],
            ["Thanks!", "Short gist.\n\nFull detail."],
        )
        self.assertEqual([turn[3] for turn in turns], ["voice", None])
        self.assertNotIn("---", turns[1][1])


class VoiceStateTests(unittest.TestCase):
    def test_old_conversation_schema_migrates_and_round_trips_via(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = str(Path(temp_dir) / "state.db")
            db = sqlite3.connect(db_path)
            db.execute(
                "CREATE TABLE conversation ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, "
                "role TEXT NOT NULL, body TEXT NOT NULL, at REAL)"
            )
            db.commit()
            db.close()

            state = State(db_path)
            try:
                columns = {
                    row["name"] for row in state.db.execute(
                        "PRAGMA table_info(conversation)")
                }
                self.assertIn("via", columns)
                state.log_turn("User", "Spoken turn", "project-a", at=1.0, via="voice")
                self.assertEqual(
                    state.recent_turns_at("project-a"),
                    [("User", "Spoken turn", 1.0, "voice")],
                )
                self.assertEqual(state.recent_turns("project-a"), [("User", "Spoken turn")])
            finally:
                state.db.close()


class VoiceAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.no_lock = Path(self.temp_dir.name) / "no-lock.json"
        self.servers = []
        self.threads = []
        self.loops = []
        self.loop_threads = []

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(timeout=5)
        for loop in self.loops:
            loop.call_soon_threadsafe(loop.stop)
        for thread in self.loop_threads:
            thread.join(timeout=5)
        for loop in self.loops:
            loop.close()
        self.temp_dir.cleanup()

    def start_server(self, bridge):
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(bridge))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append(server)
        self.threads.append(thread)
        return f"http://127.0.0.1:{server.server_port}"

    def post_json(self, url, path, payload, content_type="application/json"):
        request = Request(
            url + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": content_type},
            method="POST",
        )
        with patch.object(run_server.shell_lock, "LOCK_FILE", self.no_lock):
            with urlopen(request, timeout=5) as response:
                return response.headers, response.read()

    def get_json(self, url, path):
        with patch.object(run_server.shell_lock, "LOCK_FILE", self.no_lock):
            with urlopen(url + path, timeout=5) as response:
                return json.loads(response.read())

    def test_history_includes_voice_channel(self):
        state = State(str(Path(self.temp_dir.name) / "history.db"))
        state.log_turn("User", "Spoken turn", "project-a", at=1.0, via="voice")
        self.addCleanup(state.db.close)
        bridge = SimpleNamespace(
            alfred=SimpleNamespace(state=state),
            default_project="project-a",
        )
        url = self.start_server(bridge)

        self.assertEqual(
            self.get_json(url, "/api/history")["turns"],
            [["User", "Spoken turn", 1.0, "voice"]],
        )

    def test_chat_returns_spoken_text_and_only_voice_is_voice_mode(self):
        class FakeBridge:
            def __init__(self):
                self.calls = []

            def chat(self, message, project_id, attachments=None, *, via="text"):
                self.calls.append((message, project_id, attachments, via))
                return "# Hello **there**.\n---\nFull detail follows."

            def take_camera_evidence(self):
                return None

        bridge = FakeBridge()
        url = self.start_server(bridge)
        reply = "# Hello **there**.\n\nFull detail follows."

        _headers, response = self.post_json(url, "/api/chat", {
            "message": "Hello Alfred",
            "project_id": "project-a",
            "via": "voice",
        })
        self.assertEqual(
            json.loads(response),
            {"reply": reply, "spoken": "Hello there."},
        )
        self.assertEqual(bridge.calls[-1], ("Hello Alfred", "project-a", None, "voice"))

        self.post_json(url, "/api/chat", {
            "message": "Hello again",
            "via": "anything else",
        })
        self.assertEqual(bridge.calls[-1], ("Hello again", None, None, "text"))

    def test_tts_receives_markdown_stripped_text(self):
        class FakeBridge:
            def __init__(self):
                self.text = None

            def synthesize(self, text):
                self.text = text
                return b"wav bytes"

        bridge = FakeBridge()
        url = self.start_server(bridge)
        _headers, response = self.post_json(url, "/api/tts", {
            "text": "# Hello **there**",
        })

        self.assertEqual(bridge.text, "Hello there")
        self.assertEqual(response, b"wav bytes")

    def test_stt_maps_content_types(self):
        class FakeBridge:
            def __init__(self):
                self.formats = []

            def transcribe(self, _audio, fmt):
                self.formats.append(fmt)
                return fmt

        bridge = FakeBridge()
        url = self.start_server(bridge)
        for content_type, expected in (
            ("audio/webm", "webm"),
            ("audio/ogg", "ogg"),
            ("audio/wav", "wav"),
            ("audio/mp4", "mp4"),
            ("audio/x-m4a", "mp4"),
            ("audio/aac", "mp4"),
            ("application/octet-stream", "webm"),
        ):
            request = Request(
                url + "/api/stt",
                data=b"short audio",
                headers={"Content-Type": content_type},
                method="POST",
            )
            with patch.object(run_server.shell_lock, "LOCK_FILE", self.no_lock):
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(json.loads(response.read())["text"], expected)
        self.assertEqual(
            bridge.formats,
            ["webm", "ogg", "wav", "mp4", "mp4", "mp4", "webm"],
        )

    def test_status_reports_cached_local_voice_availability(self):
        loop = asyncio.new_event_loop()
        loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
        loop_thread.start()
        self.loops.append(loop)
        self.loop_threads.append(loop_thread)
        state = SimpleNamespace(
            pending_actions=lambda: [],
            all_nodes=lambda: [],
            active_projects=lambda: [],
            undelivered=lambda: [],
            recent_notices=lambda: [],
        )
        alfred = SimpleNamespace(
            live_workers_by_node=AsyncMock(return_value={}),
            bus=SimpleNamespace(
                seen_nodes=AsyncMock(return_value=[]),
                workers=AsyncMock(return_value=[]),
            ),
            state=state,
            cfg={"bus": {"kind": "local"}},
            sight=SimpleNamespace(status=lambda: {}),
            presence=SimpleNamespace(status=lambda: {}),
            hands=SimpleNamespace(status=lambda: {}),
            cat=SimpleNamespace(list=lambda: []),
            companion=SimpleNamespace(status=lambda: {}),
            local_node_id="voice-test",
        )
        bridge = run_server.Bridge(alfred, loop)
        bridge.speech_available = Mock(return_value=set())
        url = self.start_server(bridge)

        with (
            patch.object(run_server.importlib.util, "find_spec", return_value=object()) as find_spec,
            patch.object(run_server.shutil, "which", return_value="/usr/bin/piper") as which,
        ):
            first = self.get_json(url, "/api/status")["voice"]
            second = self.get_json(url, "/api/status")["voice"]

        self.assertEqual(first, second)
        self.assertTrue(first["stt"])
        self.assertTrue(first["tts"])
        self.assertEqual(first["stt_hint"], run_server.STT_HINT)
        self.assertEqual(first["tts_hint"], run_server.TTS_HINT)
        find_spec.assert_called_once_with("faster_whisper")
        which.assert_called_once_with("piper")
        self.assertEqual(self.get_json(url, "/api/status")["presence"], {})
