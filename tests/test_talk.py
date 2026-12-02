import asyncio
import json
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, time as dt_time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, patch

import run_server
from alfred.bus.local import LocalBus
from alfred.core.alfred import Alfred
from alfred.core.memory import Memory
from alfred.core.state import State


class Clock:
    def __init__(self, now=1_700_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class TalkStateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def test_followups_dedupe_unasked_topics_and_preserve_asked_history(self):
        first = self.state.add_followup(
            "Job interview", "First detail", due_at=100.0)
        updated = self.state.add_followup(
            "JOB INTERVIEW", "Updated detail", due_at=200.0)
        self.assertEqual(first, updated)
        row = self.state.followups()[0]
        self.assertEqual(row["topic"], "Job interview")
        self.assertEqual(row["detail"], "Updated detail")
        self.assertEqual(row["due_at"], 200.0)

        self.assertTrue(self.state.mark_followup_asked(first, 300.0))
        repeated = self.state.add_followup(
            "job interview", "A later check-in")
        self.assertNotEqual(first, repeated)
        self.assertFalse(self.state.delete_followup(9999))
        self.assertTrue(self.state.delete_followup(repeated))

    def test_open_followups_obey_due_age_and_asked_rules(self):
        now = 1_800_000_000.0

        def add(topic, due_at, mentioned_at):
            followup_id = self.state.add_followup(topic, topic, due_at)
            self.state.db.execute(
                "UPDATE followups SET mentioned_at=? WHERE id=?",
                (mentioned_at, followup_id),
            )
            self.state.db.commit()
            return followup_id

        future = add("future due", now + 13 * 60 * 60, now)
        past = add("past due", now - 60, now - 24 * 60 * 60)
        old = add("fifteen days old", now - 60, now - 15 * 24 * 60 * 60)
        asked = add("already asked", now - 60, now - 24 * 60 * 60)
        self.state.mark_followup_asked(asked, now)
        fresh = add("too fresh", None, now - 5 * 60 * 60)
        ready = add("ready to ask", None, now - 7 * 60 * 60)

        opened = self.state.open_followups(now, limit=10)
        self.assertEqual(
            [item["id"] for item in opened],
            [ready, past],
        )
        all_ids = {item["id"] for item in self.state.followups(limit=50)}
        self.assertEqual(all_ids, {future, past, old, asked, fresh, ready})

    def test_confirm_fact_accepts_a_subject(self):
        original = self.state.learn(
            "his_tone", "warm", subject="style", confidence="inferred")
        confirmed = self.state.confirm_fact("his_tone", subject="style")
        self.assertNotEqual(original, confirmed)
        fact = self.state.facts_detail("style")[0]
        self.assertEqual((fact["value"], fact["confidence"]), ("warm", "stated"))
        self.assertIsNone(self.state.confirm_fact("missing", subject="style"))

    def test_turn_helpers_count_and_retrieve_across_projects(self):
        self.state.log_turn("User", "first", "project-a")
        self.state.log_turn("Alfred", "reply", "project-a")
        self.state.log_turn("User", "second", "project-b")
        self.assertEqual(self.state.count_turns("User"), 2)
        self.assertEqual(
            self.state.recent_user_messages(limit=2), ["first", "second"])


class MemoryTalkTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))
        self.clock = Clock()
        self.memory = Memory(self.state, clock=self.clock)

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def test_style_and_followup_briefings_and_asked_tracking(self):
        self.state.learn(
            "avoid_phrases", "Great question", subject="style",
            confidence="stated")
        self.state.learn(
            "his_tone", "warm and direct", subject="style",
            confidence="inferred")
        followup_id = self.state.add_followup(
            "physics exam", "Final is next week",
            due_at=self.clock.now + 60 * 60)

        style = self.memory.style_briefing()
        followups = self.memory.followups_briefing()
        self.assertIn("his_tone: warm and direct", style)
        self.assertIn("never force his slang", style)
        self.assertLess(style.index("avoid_phrases"), style.index("his_tone"))
        self.assertIn("physics exam: Final is next week", followups)
        self.assertIn("at most one, naturally", followups)
        self.assertEqual(self.state.followups()[0]["id"], followup_id)

        self.memory.note_asked("Hope the project goes well.")
        self.assertIsNone(
            self.state.followups()[0]["asked_at"])
        self.memory.note_asked("How did the physics exam go?")
        self.assertEqual(
            self.state.followups()[0]["asked_at"], self.clock.now)
        self.assertIn("How we talk:", self.memory.command(
            "what do you remember about me"))
        self.assertIn("his_tone", self.memory.command(
            "what do you remember about me"))
        self.assertEqual(self.state.open_followups(self.clock.now), [])

    def test_correction_and_inside_joke_commands_are_exact_and_model_free(self):
        self.assertEqual(
            self.memory.command('Alfred, don\'t say "Great question"!'),
            "Fair. I'll stop saying that.",
        )
        self.assertEqual(
            self.memory.command("stop saying 'great question'"),
            "Fair. I'll stop saying that.",
        )
        self.assertEqual(
            self.memory.command("dont say anything to mom."),
            "Fair. I'll stop saying that.",
        )
        self.assertEqual(
            self.state.recall_fact("avoid_phrases", subject="style"),
            "Great question; anything to mom",
        )
        self.assertEqual(
            self.memory.command("keep it shorter."),
            "Got it, shorter.",
        )
        self.assertEqual(
            self.memory.command("you talk too much"),
            "Got it, shorter.",
        )
        self.assertEqual(
            self.state.recall_fact("reply_length", subject="style"),
            "short: a sentence or two unless he asks for more",
        )
        self.assertEqual(
            self.memory.command("longer replies are fine."),
            "Okay, I'll say more when it's worth it.",
        )
        self.assertEqual(
            self.state.recall_fact("reply_length", subject="style"),
            "longer is fine when there's something worth saying",
        )
        self.assertEqual(
            self.memory.command(
                "don't talk like that",
                last_reply="Certainly! I am here to assist you.",
            ),
            "Fair, that came out stiff. I'll talk to you more like I actually would.",
        )
        self.assertEqual(
            self.state.recall_fact("avoid_like", subject="style"),
            "Certainly! I am here to assist you.",
        )
        self.assertEqual(
            self.memory.command("that sounded robotic"),
            "Fair, that came out stiff. I'll talk to you more like I actually would.",
        )
        self.assertEqual(
            self.memory.command("remember this: the blue mug is lucky"),
            "Noted. I won't forget that one.",
        )
        self.assertEqual(
            self.memory.command("inside joke: the moon owes us five dollars"),
            "Noted. I won't forget that one.",
        )
        moments = self.state.experiences(kind="moment", limit=5)
        self.assertEqual(len(moments), 2)
        self.assertEqual(
            self.state.experience(moments[-1]["id"])["summary"],
            "the blue mug is lucky",
        )
        self.assertIsNone(self.memory.command("stop"))
        self.assertIsNone(self.memory.command("don't"))


class AlfredTalkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "talk-tests"},
            "sight": {"enabled": False},
            "presence": {"enabled": False},
        })
        self.project_id = self.core.state.create_project("Talk project")

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def test_style_correction_uses_last_reply_without_calling_a_model(self):
        self.core.state.log_turn(
            "Alfred", "I am ready to assist.", self.project_id)
        with patch(
            "alfred.core.alfred.llm.complete",
            side_effect=AssertionError("style commands must not call a model"),
        ):
            reply = await self.core.converse(
                "don't talk like that", self.project_id)
        self.assertIn("more like I actually would", reply)
        self.assertEqual(
            self.core.state.recall_fact("avoid_like", subject="style"),
            "I am ready to assist.",
        )

    async def test_style_and_followup_briefings_reach_speech_not_planner(self):
        self.core.state.learn(
            "his_tone", "warm and direct", subject="style",
            confidence="stated")
        self.core.state.add_followup(
            "exam", "Final is tomorrow", due_at=time.time() + 60 * 60)
        with (
            patch.object(
                self.core, "_network_capabilities", new_callable=AsyncMock,
                return_value=["code.test"],
            ),
            patch.object(
                self.core, "_offline_hands", new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "alfred.core.alfred.planner.plan",
                new_callable=AsyncMock, return_value=[],
            ) as plan,
            patch(
                "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                return_value="I hear you.",
            ) as complete,
            patch.object(self.core, "_learn_in_background"),
        ):
            await self.core.converse(
                "What should I do about my schedule?", self.project_id)

        planner_briefing = plan.await_args.args[1]
        speech_prompt = complete.await_args.args[0]
        self.assertIn("his_tone: warm and direct", speech_prompt)
        self.assertIn("exam: Final is tomorrow", speech_prompt)
        self.assertNotIn("his_tone: warm and direct", planner_briefing)
        self.assertNotIn("exam: Final is tomorrow", planner_briefing)

    async def test_learn_from_saves_valid_and_undated_followups(self):
        results = {
            "facts": [],
            "followups": [
                {
                    "topic": "exam",
                    "detail": "Final exam for biology",
                    "when": "2032-05-17",
                },
                {
                    "topic": "interview",
                    "detail": "A new job interview",
                    "when": "not-a-date",
                },
            ],
        }
        with patch(
            "alfred.core.alfred.llm.complete_json",
            new_callable=AsyncMock, return_value=results,
        ) as complete_json:
            await self.core._learn_from(
                "I have a biology exam and a job interview coming up.")

        followups = {
            item["topic"]: item for item in self.core.state.followups(limit=50)
        }
        expected = datetime.combine(
            date(2032, 5, 17), dt_time(18, 0)).timestamp()
        self.assertEqual(followups["exam"]["due_at"], expected)
        self.assertIsNone(followups["interview"]["due_at"])
        self.assertIn(date.today().isoformat(), complete_json.await_args.args[0])

    async def test_passive_style_learning_runs_on_twentieth_user_turn(self):
        for index in range(19):
            self.core._remember(
                f"message {index}", "reply", [], f"project-{index % 2}")
        self.assertEqual(self.core.state.count_turns("User"), 19)
        with patch(
            "alfred.core.alfred.llm.complete_json",
            new_callable=AsyncMock,
            return_value={
                "length": "short messages",
                "tone": "warm",
                "slang": "",
                "humor": "dry",
            },
        ) as complete_json:
            self.core._remember("message 19", "reply", [], "project-b")
            await asyncio.gather(*tuple(self.core._bg_tasks))

        self.assertEqual(complete_json.await_count, 1)
        facts = {
            fact["key"]: fact
            for fact in self.core.state.facts_detail("style")
        }
        self.assertEqual(facts["his_length"]["value"], "short messages")
        self.assertEqual(facts["his_tone"]["confidence"], "inferred")
        self.assertEqual(facts["his_humor"]["value"], "dry")
        self.assertNotIn("his_slang", facts)


class TalkMemoryAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "talk-api"},
            "sight": {"enabled": False},
            "presence": {"enabled": False},
        })
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(
            target=self._run_loop, daemon=True)
        self.loop_thread.start()
        self.bridge = run_server.Bridge(self.core, self.loop)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(self.bridge))
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=5)
        self.loop.close()
        self.core.state.db.close()
        self.temp_dir.cleanup()

    def request_json(self, method, path, payload=None, *, locked=False):
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with (
            patch("run_server.shell_lock.is_set", return_value=locked),
            patch("run_server.shell_lock.token_valid", return_value=False),
        ):
            try:
                with urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as exc:
                return exc.code, json.loads(exc.read())

    def test_payload_style_fact_subjects_and_followup_delete(self):
        self.core.state.learn(
            "his_tone", "warm", subject="style", confidence="inferred")
        followup_id = self.core.state.add_followup(
            "trip", "Leaving next week", due_at=time.time() + 3600)
        code, payload = self.request_json("GET", "/api/memory")
        self.assertEqual(code, 200)
        self.assertEqual(
            set(payload),
            {"facts", "style", "followups", "experiences", "procedures"},
        )
        self.assertEqual(payload["style"][0]["key"], "his_tone")
        self.assertEqual(payload["followups"][0]["id"], followup_id)

        bad_code, _ = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "his_tone", "value": "casual", "subject": "other"},
        )
        self.assertEqual(bad_code, 400)
        code, payload = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "his_tone", "value": "casual", "subject": "style"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["style"][0]["value"], "casual")
        self.assertEqual(payload["facts"], [])

        code, payload = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "his_tone", "confirm": True, "subject": "style"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["style"][0]["confidence"], "stated")
        code, payload = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "his_tone", "forget": True, "subject": "style"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["style"], [])

        code, payload = self.request_json(
            "POST", "/api/memory/followup",
            {"id": followup_id, "delete": True},
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["followups"], [])

    def test_followup_delete_respects_the_password_lock(self):
        followup_id = self.core.state.add_followup(
            "appointment", "Tomorrow", due_at=time.time() + 3600)
        code, payload = self.request_json(
            "POST", "/api/memory/followup",
            {"id": followup_id, "delete": True}, locked=True,
        )
        self.assertEqual(code, 401)
        self.assertEqual(payload["error"], "locked")
        self.assertEqual(len(self.core.state.followups()), 1)
