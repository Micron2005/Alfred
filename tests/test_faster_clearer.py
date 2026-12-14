"""Speed and hearing fixes measured on the Zenbook (14 Dec 2026)."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred import voice
from alfred.bus.local import LocalBus
from alfred.contracts import Task
from alfred.core import planner
from alfred.core.alfred import Alfred, simple_arithmetic


class SimpleArithmeticTests(unittest.TestCase):
    def test_two_numbers_and_one_operator_are_worked_out(self):
        cases = {
            "what's 12 times 7?": "= 84",
            "Alfred, what is 10 / 4": "= 2.5",
            "3.5 + 1.25": "= 4.75",
            "how much is 100 minus 1": "= 99",
            "what is 6 x 7": "= 42",
        }
        for message, expected in cases.items():
            found = simple_arithmetic(message)
            self.assertIsNotNone(found, message)
            self.assertTrue(found.endswith(expected), (message, found))

    def test_anything_else_goes_the_usual_way(self):
        for message in ("hello", "what is the bracket size", "what is 2+2+2",
                        "7 divided by 0", "set a timer for 5 minutes",
                        "what's 12 times 7 in metres"):
            self.assertIsNone(simple_arithmetic(message), message)


class HearingTests(unittest.TestCase):
    def test_whisper_weighs_five_guesses_and_knows_his_words(self):
        options = voice.whisper_options()
        self.assertEqual(options["beam_size"], 5)
        self.assertEqual(options["language"], "en")
        for word in ("Alfred", "Zenbook", "Onshape", "Creality", "Pi"):
            self.assertIn(word, options["initial_prompt"])

    def test_piper_runs_through_python_when_its_cli_is_not_on_path(self):
        with (
            patch.object(voice.shutil, "which", return_value=None),
            patch.object(voice.importlib.util, "find_spec", return_value=object()),
        ):
            self.assertEqual(voice.piper_command(), [voice.sys.executable, "-m", "piper"])
        with patch.object(voice.shutil, "which", return_value="C:/bin/piper.exe"):
            self.assertEqual(voice.piper_command(), ["piper"])
        with (
            patch.object(voice.shutil, "which", return_value=None),
            patch.object(voice.importlib.util, "find_spec", return_value=None),
        ):
            self.assertIsNone(voice.piper_command())


class SmallTalkPromptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {"state_db": str(Path(self.tmp.name) / "state.db"),
                     "ollama_url": "http://127.0.0.1:9"},
            "worker": {"id": "test-worker"},
            "sight": {"enabled": False},
        })
        self.pid = self.core.state.create_project("Household", "General running of the house")
        old = Task(capability="ui.act", prompt="type Bonjour", project_id=self.pid)
        self.core.state.enqueue(old)
        self.core.state.finish(old.id, "ok", summary="Type 'Bonjour!' into the window in front")
        for target in ("_network_capabilities", "_offline_hands"):
            self.enterContext(patch.object(self.core, target, new_callable=AsyncMock,
                                           return_value=[] if target == "_network_capabilities" else {}))
        self.enterContext(patch.object(self.core.sight, "briefing", return_value=""))
        self.enterContext(patch.object(self.core.hands, "briefing", return_value=""))
        self.enterContext(patch.object(self.core, "_learn_in_background"))
        self.speak = self.enterContext(patch.object(
            self.core, "_speak", new_callable=AsyncMock, return_value="Evening."))
        self.plan = self.enterContext(patch.object(
            planner, "plan", new_callable=AsyncMock, return_value=[]))

    def tearDown(self):
        self.core.state.db.close()
        self.tmp.cleanup()

    async def test_hello_leaves_old_jobs_out_of_the_prompt(self):
        await self.core.converse("hello", self.pid)
        briefing = self.speak.await_args.args[1]
        self.assertNotIn("Recent work", briefing)
        self.assertNotIn("Bonjour", briefing)
        self.plan.assert_not_awaited()

    async def test_real_requests_still_see_recent_work(self):
        self.assertIn("Bonjour", self.core.state.briefing(self.pid))

    async def test_a_simple_sum_skips_the_planner_and_gives_the_answer(self):
        await self.core.converse("what's 12 times 7?", self.pid)
        self.plan.assert_not_awaited()
        findings = self.speak.await_args.args[3]
        self.assertTrue(any("= 84" in f for f in findings), findings)
        self.assertNotIn("Recent work", self.speak.await_args.args[1])

    async def test_an_old_conversation_does_not_open_a_new_hello(self):
        long_ago = __import__("time").time() - 36 * 3600
        self.core.state.log_turn("User", "open youtube", self.pid, at=long_ago)
        self.core.state.log_turn("Alfred", "We still can't open YouTube.", self.pid, at=long_ago + 5)
        await self.core.converse("hello", self.pid)
        recent = self.speak.await_args.args[2]
        self.assertNotIn("YouTube", recent)

    async def test_a_conversation_still_going_is_kept(self):
        now = __import__("time").time()
        self.core.state.log_turn("User", "the bracket is 40 mm", self.pid, at=now - 600)
        self.core.state.log_turn("Alfred", "Noted, 40 mm.", self.pid, at=now - 590)
        await self.core.converse("make it 45 instead", self.pid)
        recent = self.speak.await_args.args[2]
        self.assertIn("40 mm", recent)

    async def test_small_talk_sees_only_the_last_two_turns(self):
        now = __import__("time").time()
        for i, (role, text) in enumerate([("User", "open youtube"), ("Alfred", "YouTube failed."),
                                          ("User", "ok"), ("Alfred", "Right.")]):
            self.core.state.log_turn(role, text, self.pid, at=now - 300 + i)
        await self.core.converse("thanks", self.pid)
        recent = self.speak.await_args.args[2]
        self.assertNotIn("YouTube", recent)
        self.assertIn("Right.", recent)


class KeepLoadedTests(unittest.TestCase):
    def test_keep_alive_written_as_text_is_sent_as_a_number(self):
        from alfred import llm
        for given, sent in (("-1", -1), (" 300 ", 300), (-1, -1), ("30m", "30m")):
            _url, payload, _h, _x = llm._ollama("hi", "sys", "m", {"keep_alive": given}, 5, False)
            self.assertEqual(payload["keep_alive"], sent)

    def test_the_model_stays_loaded_by_default(self):
        from alfred import llm
        _url, payload, _h, _x = llm._ollama("hi", "sys", "m", {}, 5, False)
        self.assertEqual(payload["keep_alive"], -1)

    def test_warming_asks_for_one_token_with_the_persona(self):
        from alfred import llm
        sent = {}
        def fake_post(url, payload, timeout, headers):
            sent.update(payload)
            return {"response": "."}
        with patch.object(llm, "_post", fake_post):
            asyncio.run(llm.warm({"core": {"model": "m"}}, "PERSONA"))
        self.assertEqual((sent["system"], sent["options"]["num_predict"]), ("PERSONA", 1))


class UnquoteReplyTests(unittest.TestCase):
    def test_a_reply_wrapped_in_quotes_loses_them(self):
        from alfred.core.alfred import unquote_reply
        self.assertEqual(unquote_reply('"Long day, huh? Want to talk about it?"'),
                         "Long day, huh? Want to talk about it?")
        self.assertEqual(unquote_reply("“Good evening, sir.”"), "Good evening, sir.")

    def test_quotes_inside_a_reply_stay(self):
        from alfred.core.alfred import unquote_reply
        for kept in ('He said "fine" and left.', '"Fine," he said. "Go on."', "Hello."):
            self.assertEqual(unquote_reply(kept), kept)


if __name__ == "__main__":
    unittest.main()
