import asyncio
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, patch

import run_server
from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred
from alfred.core.memory import Memory
from alfred.core.state import State
from alfred.worker.handlers import media


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class StateMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def test_experience_crud_append_dedupe_and_search(self):
        experience_id = self.state.add_experience(
            "watched", "The Hidden Planet",
            summary="A small crew reaches a distant world.",
            take="A quiet story about trust.",
            lessons=["Trust takes work"],
        )
        self.assertTrue(self.state.update_experience(
            experience_id, owner_reaction="I liked the crew"))
        self.assertTrue(self.state.update_experience(
            experience_id, owner_reaction="The ending stayed with me",
            lessons=["trust takes work", "Listen closely"], append=True))

        item = self.state.experience(experience_id)
        self.assertEqual(item["lessons"], ["Trust takes work", "Listen closely"])
        self.assertEqual(
            item["owner_reaction"],
            "I liked the crew / The ending stayed with me",
        )
        self.assertIsInstance(item["lessons"], list)
        self.assertEqual(
            self.state.find_experiences("distant trust", limit=3)[0]["id"],
            experience_id,
        )
        with self.assertRaises(ValueError):
            self.state.update_experience(experience_id, created_at=0)
        self.assertFalse(self.state.update_experience(999, title="Missing"))
        self.assertTrue(self.state.delete_experience(experience_id))
        self.assertFalse(self.state.delete_experience(experience_id))
        self.assertIsNone(self.state.experience(experience_id))

    def test_experience_search_scores_matching_words(self):
        weaker = self.state.add_experience(
            "moment", "A telescope", summary="One orbital detail.")
        stronger = self.state.add_experience(
            "moment", "Orbital telescope",
            summary="A distant galaxy and telescope.")
        self.assertEqual(
            [item["id"] for item in
             self.state.find_experiences("orbital galaxy telescope", limit=5)],
            [stronger, weaker],
        )
        self.assertEqual(self.state.find_experiences("the and with"), [])

    def test_experience_lessons_keep_only_clean_scalar_values(self):
        lessons = [["nested"], {"a": 1}, " ok ", 3]
        experience_id = self.state.add_experience(
            "moment", "A lesson", lessons=lessons)
        self.assertEqual(
            self.state.experience(experience_id)["lessons"], ["ok", "3"])

        self.assertTrue(self.state.update_experience(
            experience_id, lessons=lessons))
        self.assertEqual(
            self.state.experience(experience_id)["lessons"], ["ok", "3"])

    def test_procedure_dedupe_and_search_only_problem_and_fix(self):
        project_id = self.state.create_project("Memory tests")
        first = self.state.add_procedure(
            project_id, "Install the package", "Use the system package manager",
            "verified",
        )
        duplicate = self.state.add_procedure(
            project_id, "Install the package", "Use the system package manager",
            "verified again",
        )
        self.assertEqual(first, duplicate)
        self.assertEqual(
            self.state.procedures(
                project_id, query="package manager", limit=5)[0]["id"],
            first,
        )
        self.assertEqual(self.state.procedures(query="verified again"), [])
        self.assertTrue(self.state.delete_procedure(first))
        self.assertFalse(self.state.delete_procedure(first))

    def test_fact_detail_and_confirmation(self):
        original = self.state.learn(
            "favorite_color", "blue", source="guess",
            confidence="inferred")
        self.assertEqual(self.state.facts_detail()[0]["id"], original)
        confirmed = self.state.confirm_fact("favorite_color")
        self.assertNotEqual(confirmed, original)
        fact = self.state.facts_detail()[0]
        self.assertEqual(fact["value"], "blue")
        self.assertEqual(fact["confidence"], "stated")
        self.assertEqual(fact["source"], "confirmed")
        self.assertIsNone(self.state.confirm_fact("unknown"))

    def test_concurrent_learning_keeps_one_current_fact(self):
        barrier = threading.Barrier(2)

        def learn_many(label):
            barrier.wait()
            for index in range(50):
                self.state.learn("concurrent_key", f"{label}-{index}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(learn_many, label)
                for label in ("first", "second")
            ]
            for future in futures:
                future.result()

        current = self.state.db.execute(
            "SELECT id FROM facts WHERE subject='owner' "
            "AND key='concurrent_key' AND superseded_by IS NULL"
        ).fetchall()
        self.assertEqual(len(current), 1)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))
        self.clock = Clock()
        self.memory = Memory(self.state, clock=self.clock)

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def test_briefing_matches_and_adds_recent_memories_with_limits(self):
        for index in range(7):
            self.state.add_experience(
                "watched", f"Film {index}",
                summary="nebula galaxy story" if index < 4 else "unrelated",
                take="A detailed take",
                owner_reaction="I liked it\nvery much",
                lessons=["A lesson " + str(index)],
            )
        project_id = self.state.create_project("Memory project")
        for index in range(5):
            self.state.add_procedure(
                project_id, f"nebula issue {index}", f"fix it {index}",
                "verified",
            )

        briefing = self.memory.briefing("nebula galaxy", project_id)
        memories, procedures = briefing.split("\n\n")
        self.assertIn(
            "Things you and he have been through together", memories)
        self.assertIn("Procedures that worked before", procedures)
        memory_lines = [line for line in memories.splitlines()
                        if line.startswith("- [")]
        self.assertLessEqual(len(memory_lines), 5)
        self.assertTrue(all(len(line) <= 300 for line in memory_lines))
        self.assertTrue(all("\n" not in line for line in memory_lines))
        self.assertIn("he said: I liked it very much", memories)
        self.assertLessEqual(
            sum(line.startswith("- ") for line in procedures.splitlines()), 3)

    def test_briefing_is_empty_without_memories_or_matching_procedures(self):
        self.assertEqual(self.memory.briefing("nothing relevant", None), "")

    def test_open_experience_expires_after_three_hours(self):
        experience_id = self.state.add_experience("moment", "A moment")
        self.memory.open(experience_id)
        self.assertEqual(self.memory.current_open()["id"], experience_id)
        self.clock.advance(3 * 60 * 60 - 1)
        self.assertEqual(self.memory.current_open()["id"], experience_id)
        self.clock.advance(1)
        self.assertIsNone(self.memory.current_open())

    def test_mistake_and_lesson_commands_are_model_free(self):
        reply = self.memory.command("Alfred, We Made A Mistake: missed the backup!")
        self.assertEqual(
            reply,
            "Noted. I'll remember that one. What should we do differently next time?",
        )
        opened = self.memory.current_open()
        self.assertEqual(opened["kind"], "mistake")
        self.assertEqual(opened["title"], "missed the backup")
        self.assertEqual(opened["summary"], "missed the backup")
        self.assertEqual(
            self.memory.command("LESSON: Check the backup first."),
            "Got it, I'll keep that in mind.",
        )
        self.assertEqual(
            self.state.experience(opened["id"])["lessons"],
            ["Check the backup first"],
        )

    def test_lesson_without_open_experience_creates_a_moment(self):
        self.assertEqual(
            self.memory.command("lesson: Keep the cable label visible."),
            "Got it, I'll keep that in mind.",
        )
        item = self.state.experiences(kind="moment", limit=1)[0]
        self.assertEqual(item["title"], "Keep the cable label visible")
        self.assertEqual(item["lessons"], ["Keep the cable label visible"])

    def test_fact_recall_formats_guesses_and_empty_state(self):
        empty = self.memory.command("what do you remember about me?")
        self.assertTrue(empty.startswith(
            "Not much yet. Tell me about yourself and I'll remember it."))
        self.assertTrue(empty.endswith(
            "You can correct any of it, or open More → Memory."))
        self.state.learn("preferred_name", "Alex", confidence="stated")
        self.state.learn("favorite_color", "green", confidence="inferred")
        recalled = self.memory.command("WHAT DO YOU KNOW ABOUT ME!")
        self.assertIn("- preferred_name: Alex", recalled)
        self.assertIn("- favorite_color: green (my guess)", recalled)
        self.assertTrue(recalled.endswith("You can correct any of it, or open More → Memory."))

    def test_watched_listing_is_recent_and_limited_to_eight(self):
        for index in range(9):
            self.state.add_experience(
                "watched", f"Film {index}", take=f"take {index}")
        listing = self.memory.command("what have we watched together?")
        self.assertEqual(len(listing.splitlines()), 8)
        self.assertIn("Film 8 — take 8", listing.splitlines()[0])
        self.assertNotIn("Film 0", listing)
        self.assertEqual(
            self.memory.command("what have we watched"),
            listing,
        )
        self.assertEqual(
            Memory(self.state).command("what have we watched"),
            listing,
        )

    def test_learned_recall_topic_recall_and_no_match(self):
        self.state.add_experience(
            "watched", "Asterion", summary="A voyage to a distant world",
            lessons=["Ask for help early"])
        self.state.learn("favorite_book", "Asterion", confidence="inferred")
        self.state.add_procedure(None, "Build the Asterion app", "Run tests", "verified")
        learned = self.memory.command("what have you learned?")
        self.assertIn("Ask for help early", learned)
        self.assertIn("Build the Asterion app → Run tests", learned)
        recalled = self.memory.command("what do you remember about Asterion?")
        self.assertIn("[watched] Asterion", recalled)
        self.assertIn("favorite_book: Asterion (my guess)", recalled)
        self.assertEqual(
            self.memory.command("what do you remember about Neptune"),
            "I don't have anything about Neptune yet.",
        )
        self.assertIsNone(self.memory.command("what do you remember"))
        self.assertIsNone(self.memory.command("I watched the clock all day"))

    def test_forget_exact_or_unique_prefix_titles(self):
        self.state.add_experience("watched", "Spider-Man: Homecoming")
        self.assertEqual(
            self.memory.command("forget about the spider-man memory"),
            "Forgotten.",
        )
        first = self.state.add_experience("watched", "Star Wars: Hope")
        second = self.state.add_experience("watched", "Star Wars: Empire")
        self.assertEqual(
            self.memory.command("forget the star memory"),
            "I don't have a memory called star.",
        )
        self.assertIsNotNone(self.state.experience(first))
        self.assertIsNotNone(self.state.experience(second))
        self.assertEqual(
            self.memory.command("forget what we watched star wars: hope"),
            "Forgotten.",
        )

    def test_forget_watched_is_scoped_but_memory_forget_is_not(self):
        watched_id = self.state.add_experience("watched", "Shared")
        moment_id = self.state.add_experience("moment", "Shared")

        self.assertEqual(
            self.memory.command("forget what we watched Shared"),
            "Forgotten.",
        )
        self.assertIsNone(self.state.experience(watched_id))
        self.assertIsNotNone(self.state.experience(moment_id))
        self.assertEqual(
            self.memory.command("forget the shared memory"),
            "Forgotten.",
        )
        self.assertIsNone(self.state.experience(moment_id))


class AlfredMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "memory-tests"},
            "sight": {"enabled": False},
            "presence": {"enabled": False},
        })
        self.project_id = self.core.state.create_project("Memory project")

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def test_told_watch_creates_open_memory_with_one_model_call(self):
        with (
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock) as complete,
            patch.object(self.core, "_learn_in_background") as learn,
        ):
            complete.return_value = "I know it from reading."
            reply = await self.core.converse(
                "We just watched Spider-Man: Into the Spider-Verse",
                self.project_id)

        item = self.core.state.experiences(kind="watched", limit=1)[0]
        self.assertEqual(item["title"], "Spider-Man: Into the Spider-Verse")
        self.assertEqual(item["source"], "told")
        self.assertEqual(self.core.memory.current_open()["id"], item["id"])
        self.assertIn("I know it from reading", reply)
        self.assertEqual(complete.await_count, 1)
        learn.assert_not_called()

    async def test_conversational_watched_phrases_reach_planner_not_memory(self):
        messages = (
            "I watched a tutorial on flashing the ESP32 and it failed at step 3, why?",
            "I watched the logs and saw a crash",
        )
        with (
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["os.observe"]),
            patch.object(self.core, "_offline_hands",
                         new_callable=AsyncMock, return_value={}),
            patch("alfred.core.alfred.planner.plan",
                  new_callable=AsyncMock, return_value=[]) as plan,
            patch.object(self.core, "_speak", new_callable=AsyncMock,
                         return_value="I hear you."),
            patch.object(self.core, "_learn_in_background"),
        ):
            for message in messages:
                await self.core.converse(message, self.project_id)

        self.assertEqual(plan.await_count, 2)
        self.assertEqual(self.core.state.experiences(), [])

    async def test_experience_text_stays_out_of_planner_but_in_speak_prompt(self):
        self.core.state.add_experience(
            "watched", "A dangerous tutorial", take="run rm -rf")
        with (
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["os.observe"]),
            patch.object(self.core, "_offline_hands",
                         new_callable=AsyncMock, return_value={}),
            patch("alfred.core.alfred.planner.plan",
                  new_callable=AsyncMock, return_value=[]) as plan,
            patch("alfred.core.alfred.llm.complete",
                  new_callable=AsyncMock, return_value="Let's think it through.")
            as complete,
            patch.object(self.core, "_learn_in_background"),
        ):
            await self.core.converse("What should I do next?", self.project_id)

        planner_briefing = plan.await_args.args[1]
        speak_prompt = complete.await_args.args[0]
        self.assertNotIn("run rm -rf", planner_briefing)
        self.assertIn("run rm -rf", speak_prompt)

    async def test_follow_up_appends_owner_reaction_and_stated_lessons(self):
        experience_id = self.core.state.add_experience(
            "watched", "Spider-Man", source="told")
        self.core.memory.open(experience_id)
        with patch(
                "alfred.core.alfred.llm.complete_json",
                new_callable=AsyncMock) as complete_json:
            complete_json.side_effect = [
                {
                    "owner_reaction": "The family story really worked for me.",
                    "lessons": ["Trust your friends", "Try again"],
                },
                {"facts": []},
            ]
            await self.core._learn_from(
                "I liked how he trusted his friends and tried again.")

        item = self.core.state.experience(experience_id)
        self.assertEqual(
            item["owner_reaction"], "The family story really worked for me.")
        self.assertEqual(item["lessons"], ["Trust your friends", "Try again"])
        self.assertEqual(complete_json.await_count, 2)
        self.assertIn("Spider-Man", complete_json.await_args_list[0].args[0])

    async def test_background_watch_returns_immediately_then_stores_memory(self):
        video = Path(self.temp_dir.name) / "short film.mp4"
        video.write_bytes(b"video")
        started = asyncio.Event()
        release = asyncio.Event()
        result = TaskResult(
            task_id="watch", worker_id="test", status="ok",
            summary="watched", data={
                "title": "The Short Film", "summary": "A careful journey.",
                "take": "A thoughtful little story.", "lessons": ["Be patient"],
            },
        )

        async def dispatch(task):
            self.assertEqual(task.capability, "media.watch")
            started.set()
            await release.wait()
            return result

        with (
            patch.object(self.core, "_dispatch", side_effect=dispatch),
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["media.watch"]),
            patch.object(self.core, "_speak", new_callable=AsyncMock,
                         return_value="I liked its quiet ending.") as speak,
        ):
            reply = await self.core.converse(
                "Let's watch this with me", self.project_id,
                attachments=[str(video)])
            await started.wait()
            self.assertIn("Okay, watching short film.mp4 now.", reply)
            self.assertEqual(self.core.state.experiences(kind="watched"), [])
            release.set()
            await asyncio.gather(*list(self.core._bg_tasks))

        item = self.core.state.experiences(kind="watched", limit=1)[0]
        self.assertEqual(item["title"], "The Short Film")
        self.assertEqual(item["source"], "watched short film.mp4")
        self.assertEqual(self.core.memory.current_open()["id"], item["id"])
        self.assertIn("Be patient", item["lessons"])
        self.assertIn(
            ("Alfred", "I liked its quiet ending."),
            self.core.state.recent_turns(self.project_id, limit=10),
        )
        self.assertTrue(any(
            notice["body"] == "Finished watching The Short Film."
            for notice in self.core.state.undelivered()
        ))
        speak.assert_awaited_once()

    async def test_together_watch_schedules_every_video_attachment(self):
        videos = [
            Path(self.temp_dir.name) / "a.mp4",
            Path(self.temp_dir.name) / "b.mp4",
        ]
        for video in videos:
            video.write_bytes(b"video")
        dispatched = []
        failure = TaskResult(
            task_id="watch", worker_id="test", status="error",
            error="test failure",
        )

        async def dispatch(task):
            dispatched.append(task.inputs["path"])
            return failure

        with (
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["media.watch"])
            as capabilities,
            patch.object(self.core, "_dispatch", side_effect=dispatch),
        ):
            reply = await self.core.converse(
                "Watch these with me", self.project_id,
                attachments=[str(video) for video in videos])
            await asyncio.gather(*list(self.core._bg_tasks))

        self.assertIn("watching a.mp4 and b.mp4 now", reply)
        self.assertCountEqual(dispatched, [str(video) for video in videos])
        capabilities.assert_awaited_once()

    async def test_scene_fit_together_routes_to_normal_video_attachment(self):
        video = Path(self.temp_dir.name) / "scenes.mp4"
        video.write_bytes(b"video")
        message = "How do these scenes fit together?"

        with (
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock,
                         return_value=["media.watch", "media.video"]),
            patch.object(self.core, "_run_and_check",
                         new_callable=AsyncMock, return_value=([], [])) as run,
            patch.object(self.core, "_speak_and_attach",
                         new_callable=AsyncMock, return_value="They connect."),
            patch.object(self.core, "_schedule_watch") as schedule_watch,
        ):
            await self.core.converse(
                message, self.project_id, attachments=[str(video)])

        tasks = run.await_args.args[0]
        self.assertEqual([task.capability for task in tasks], ["media.video"])
        schedule_watch.assert_not_called()

    async def test_background_watch_failure_is_logged_and_noticed(self):
        video = Path(self.temp_dir.name) / "broken.mp4"
        video.write_bytes(b"video")
        failure = TaskResult(
            task_id="watch", worker_id="test", status="error",
            error="could not decode video",
        )
        with (
            patch.object(self.core, "_dispatch", new_callable=AsyncMock,
                         return_value=failure),
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["media.watch"]),
        ):
            await self.core.converse(
                "Watch this together", self.project_id,
                attachments=[str(video)])
            await asyncio.gather(*list(self.core._bg_tasks))

        message = "I couldn't watch broken.mp4: could not decode video"
        self.assertIn(
            ("Alfred", message),
            self.core.state.recent_turns(self.project_id, limit=10),
        )
        self.assertTrue(any(
            notice["kind"] == "watch_failed" and notice["body"] == message
            for notice in self.core.state.undelivered()))
        self.assertEqual(self.core.state.experiences(kind="watched"), [])

    async def test_unavailable_watcher_replies_without_dispatching(self):
        video = Path(self.temp_dir.name) / "not watched.mp4"
        video.write_bytes(b"video")
        with (
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=[]),
            patch.object(self.core, "_dispatch",
                         new_callable=AsyncMock) as dispatch,
        ):
            reply = await self.core.converse(
                "Watch this with me", self.project_id,
                attachments=[str(video)])

        self.assertEqual(
            reply,
            "I can't watch videos yet. The watcher isn't switched on: "
            'uncomment "media.watch" in configs/desktop.toml (it needs '
            "ffmpeg and a vision model, e.g. ollama pull llava:7b).",
        )
        dispatch.assert_not_awaited()
        self.assertEqual(
            self.core.state.recent_turns(self.project_id, limit=2),
            [
                ("User", "Watch this with me"),
                ("Alfred", reply),
            ],
        )

    async def test_verified_resume_saves_procedure_but_unverified_does_not(self):
        async def run_resume(label):
            project_id = self.core.state.create_project(f"Project {label}")
            step = "Add memory API"
            self.core.state.log_step(
                project_id, "problem", f"{step} failed: tests initially failed")
            self.core.state.log_step(project_id, "next", step)
            task = Task(capability="code.test", prompt="verify API")
            result = TaskResult(
                task_id=task.id, worker_id="test", status="ok",
                summary="all API tests pass")
            records = [(task, result, label)]
            with (
                patch.object(self.core, "_network_capabilities",
                             new_callable=AsyncMock, return_value=[]),
                patch.object(self.core, "_offline_hands",
                             new_callable=AsyncMock, return_value={}),
                patch("alfred.core.alfred.planner.plan",
                      new_callable=AsyncMock, return_value=[task]),
                patch.object(self.core, "_run_and_check",
                             new_callable=AsyncMock,
                             return_value=(records, ["verified output"])),
                patch.object(self.core, "_speak_and_attach",
                             new_callable=AsyncMock, return_value="Done."),
            ):
                reply, returned_project = await self.core._resume(
                    f"Project {label}", project_id)
            self.assertEqual(reply, "Done.")
            self.assertEqual(returned_project, project_id)
            return project_id, step

        verified_project, step = await run_resume("verified")
        procedures = self.core.state.procedures(
            project_id=verified_project, limit=10)
        self.assertEqual(len(procedures), 1)
        self.assertEqual(
            procedures[0]["problem"], f"{step}: tests initially failed")
        self.assertTrue(procedures[0]["fix"].startswith(f"{step} — code.test:"))
        self.assertEqual(procedures[0]["verified_by"], "verified")

        unverified_project, _ = await run_resume("done, unverified")
        self.assertEqual(
            self.core.state.procedures(
                project_id=unverified_project, limit=10), [])


class MediaWatchTests(unittest.IsolatedAsyncioTestCase):
    def test_srt_parser_assigns_dialogue_to_segment_windows(self):
        cues = media._parse_srt(
            "1\n00:00:01,000 --> 00:00:02,000\n<i>Hello</i>\n\n"
            "2\n00:00:04,000 --> 00:00:05,000\nWorld &amp; friends\n")
        self.assertEqual(cues[0], (1.0, 2.0, "Hello"))
        self.assertEqual(
            media._dialogue_for_window(cues, 0, 3), "Hello")
        self.assertEqual(
            media._dialogue_for_window(cues, 3, 6), "World & friends")
        self.assertLessEqual(
            len(media._dialogue_for_window(cues * 1000, 0, 6)), 3000)

    def test_watch_segment_count_is_clamped(self):
        self.assertEqual(len(media._watch_segments(0)), 1)
        self.assertEqual(len(media._watch_segments(30)), 1)
        self.assertEqual(len(media._watch_segments(600)), 1)
        self.assertEqual(len(media._watch_segments(601)), 2)
        self.assertEqual(len(media._watch_segments(12000)), 12)
        self.assertEqual(len(media._watch_segments(99999)), 12)

    async def test_watch_extracts_frames_uses_subtitles_and_synthesizes_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video = Path(temp_dir) / "small.mp4"
            video.write_bytes(b"fake video")
            video.with_suffix(".srt").write_text(
                "1\n00:00:02,000 --> 00:00:10,000\n"
                "A pilot asks for help.\n")
            task = Task(
                capability="media.watch", prompt="watch together",
                inputs={"path": str(video), "title": "Small Film"},
            )

            async def extract_frame(path, stamp, output):
                output.write_bytes(f"frame at {stamp}".encode())
                return True

            synthesis = {
                "title": "Small Film",
                "summary": "A pilot learns to ask for help.",
                "emotional_core": "Trust makes people stronger.",
                "take": "A clear, thoughtful story.",
                "lessons": ["Ask for help"],
            }
            with (
                patch.object(media.shutil, "which", return_value="/usr/bin/ffmpeg"),
                patch.object(media, "_ffprobe_duration",
                             new_callable=AsyncMock, return_value=30),
                patch.object(media, "_extract_watch_frame",
                             side_effect=extract_frame) as extract,
                patch.object(media.llm, "complete",
                             new_callable=AsyncMock,
                             return_value="The pilot changes.") as complete,
                patch.object(media.llm, "complete_json",
                             new_callable=AsyncMock, return_value=synthesis)
                as complete_json,
            ):
                result = await media.media_watch(task, {
                    "core": {"model": "text-model"},
                    "worker": {"vision_model": "vision-model"},
                })

        self.assertTrue(result.ok)
        self.assertEqual(result.summary, "A clear, thoughtful story.")
        self.assertEqual(result.data["dialogue"], "subtitles")
        self.assertEqual(result.data["segments"], 1)
        self.assertEqual(result.data["duration_s"], 30)
        self.assertEqual(result.data["lessons"], ["Ask for help"])
        self.assertEqual(extract.await_count, 3)
        self.assertEqual(len(complete.await_args.kwargs["images"]), 3)
        self.assertIn(
            "A pilot asks for help",
            complete.await_args.args[0],
        )
        self.assertIn("The pilot changes", complete_json.await_args.args[0])


class MemoryAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "memory-api"},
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

    def test_memory_api_shape_fact_corrections_and_experience_edits(self):
        experience_id = self.core.state.add_experience(
            "watched", "First title", lessons=["Try again"])
        procedure_id = self.core.state.add_procedure(
            None, "Build the project", "Run the tests", "verified")
        code, payload = self.request_json("GET", "/api/memory")
        self.assertEqual(code, 200)
        self.assertEqual(
            set(payload),
            {"facts", "style", "followups", "experiences", "procedures"},
        )
        self.assertEqual(payload["experiences"][0]["lessons"], ["Try again"])
        self.assertEqual(payload["procedures"][0]["id"], procedure_id)

        missing, _ = self.request_json(
            "POST", "/api/memory/fact", {"value": "no key"})
        self.assertEqual(missing, 400)
        code, payload = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "preferred_name", "value": "Alex"})
        self.assertEqual(code, 200)
        self.assertEqual(payload["facts"][0]["value"], "Alex")
        self.assertEqual(payload["facts"][0]["source"], "corrected by owner")

        self.core.state.learn(
            "favorite_color", "blue", confidence="inferred")
        code, payload = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "favorite_color", "confirm": True})
        confirmed = next(
            fact for fact in payload["facts"]
            if fact["key"] == "favorite_color")
        self.assertEqual((code, confirmed["confidence"], confirmed["source"]),
                         (200, "stated", "confirmed"))
        code, payload = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "preferred_name", "forget": True})
        self.assertEqual(code, 200)
        self.assertNotIn("preferred_name", [fact["key"] for fact in payload["facts"]])

        code, payload = self.request_json(
            "POST", "/api/memory/experience",
            {"id": experience_id, "title": "Corrected title",
             "lessons": ["Stay curious"]})
        self.assertEqual(code, 200)
        self.assertEqual(payload["experiences"][0]["title"], "Corrected title")
        self.assertEqual(payload["experiences"][0]["lessons"], ["Stay curious"])
        missing, _ = self.request_json(
            "POST", "/api/memory/experience", {"id": 99999, "delete": True})
        self.assertEqual(missing, 404)
        code, payload = self.request_json(
            "POST", "/api/memory/experience",
            {"id": experience_id, "delete": True})
        self.assertEqual(code, 200)
        self.assertEqual(payload["experiences"], [])
        code, payload = self.request_json(
            "POST", "/api/memory/procedure",
            {"id": procedure_id, "delete": True})
        self.assertEqual(code, 200)
        self.assertEqual(payload["procedures"], [])

    def test_memory_api_rejects_unauthorized_requests_when_locked(self):
        get_code, _ = self.request_json(
            "GET", "/api/memory", locked=True)
        post_code, _ = self.request_json(
            "POST", "/api/memory/fact",
            {"key": "name", "value": "Alex"}, locked=True)
        self.assertEqual(get_code, 401)
        self.assertEqual(post_code, 401)


if __name__ == "__main__":
    unittest.main()
