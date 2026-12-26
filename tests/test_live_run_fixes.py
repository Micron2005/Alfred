"""One test per fault found running Flint live with his real model, 2026-12-26."""

import asyncio
import copy
import re
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import run_server
from flint import doctor, llm
from flint.bus.local import LocalBus
from flint.config import DEFAULTS
from flint.contracts import Task, TaskResult, WorkerAdvert
from flint.core import flint as core_module
from flint.core import planner
from flint.core.flint import Flint
from flint.cadlab.crew import Task as LabTask
from flint.cadlab.notebook import Notebook
from flint.skills.helpers import JobTrack, run_helpers

ROOT = Path(__file__).resolve().parents[1]


class CoreCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = copy.deepcopy(DEFAULTS)
        cfg["core"]["state_db"] = str(Path(self.tmp.name) / "state.db")
        cfg["core"]["artifact_dir"] = str(Path(self.tmp.name) / "artifacts")
        cfg["worker"]["id"] = "desktop"
        cfg["bus"]["kind"] = "local"
        self.bus = LocalBus()
        self.core = Flint(self.bus, cfg)
        self.addCleanup(self.core.state.db.close)

    def facts(self):
        return [fact["value"] for fact in self.core.state.known_facts("owner")]


class RememberTests(CoreCase):
    async def test_remember_that_is_saved_at_once_and_reaches_later_answers(self):
        with patch.object(llm, "complete", new=AsyncMock()) as model:
            reply = await self.core.converse("Remember that the shop averages 40 cars a week.")
        model.assert_not_awaited()
        self.assertIn("remember", reply.lower())
        self.assertEqual(self.facts(), ["the shop averages 40 cars a week"])
        self.assertIn("40 cars a week", self.core._owner_briefing())

    def test_other_ways_of_asking(self):
        for message, fact in {
            "Flint, please remember that Bob is allergic to peanuts": "Bob is allergic to peanuts",
            "Don't forget that the Honda is due Friday.": "the Honda is due Friday",
            "Can you remember that my truck takes 5W-30?": "my truck takes 5W-30",
            "remember my locker is 12": "my locker is 12",
        }.items():
            self.assertIsNotNone(self.core.memory.command(message), message)
            self.assertIn(fact, self.facts())

    def test_two_facts_never_overwrite_each_other(self):
        self.core.memory.command("remember that order 12 is for Bob")
        self.core.memory.command("remember that order 13 is for Bob")
        self.assertEqual(len(self.facts()), 2)

    def test_a_fact_is_shown_once(self):
        self.core.memory.command("remember that the shop averages 40 cars a week")
        self.core.state.learn("name", "Sam")
        for shown in (self.core.memory._owner_facts(), self.core._owner_briefing()):
            self.assertEqual(shown.count("40 cars a week"), 1, shown)
            self.assertIn("name: Sam", shown)

    def test_questions_reminders_and_longer_requests_go_the_usual_way(self):
        for message in (
            "remember that time we broke the printer?", "do you remember that song",
            "remember that?", "remember to call Bob", "remember when we met",
            "remember that my name is Bob\nagain", "remember that one",
            "Remember that my dog is Max. What's the weather?",
        ):
            self.assertIsNone(self.core.memory.command(message), message)
        self.assertEqual(self.facts(), [])


class ChatIsNotAJobTests(CoreCase):
    def test_questions_about_him_are_not_jobs(self):
        for message in (
            "Hi Flint. In one sentence, who are you and where do you run?",
            "what do you run on?", "what can you do?",
        ):
            self.assertFalse(self.core._might_need_work(message), message)

    def test_real_requests_still_are(self):
        for message in ("run the tests", "who are you? also write me a script",
                        "can you open the folder", "what can you do with this file"):
            self.assertTrue(self.core._might_need_work(message), message)

    async def test_he_is_told_to_answer_from_what_he_already_knows(self):
        seen = []

        async def speak(message, briefing, *_args, **_kwargs):
            seen.append(briefing)
            return "Forty."

        with patch.object(self.core, "_speak_via", new=speak):
            await self.core.converse("how many cars per week")
        self.assertIn("recent conversation", seen[0])


class TimeLimitTests(CoreCase):
    def build(self, capability, seconds):
        entry = [{"ref": "t1", "capability": capability, "prompt": "p", "timeout_s": seconds}]
        return planner._build(entry, "p", None, [capability])[0][0].timeout_s

    def test_jobs_the_model_writes_get_enough_time(self):
        self.assertGreaterEqual(self.build("code.write", 30), 1800)
        self.assertGreaterEqual(self.build("docs.write", 30), 600)
        self.assertEqual(self.build("docs.write", 3000), 3000)
        self.assertEqual(self.build("os.observe", 30), 30)

    async def dispatch(self, task, answer):
        """Run one job against a worker that `answer`s it, and count the tries."""
        tries = []

        async def worker():
            while True:
                job = await self.bus.claim(["docs.write"], "w", wait_s=1)
                if job:
                    tries.append(job.id)
                    await answer(job)

        await self.bus.heartbeat(WorkerAdvert("w", "h", capabilities=["docs.write"]))
        runner = asyncio.create_task(worker())
        try:
            return await self.core._dispatch_now(task), tries
        finally:
            runner.cancel()

    async def test_a_job_that_ran_out_of_time_is_not_started_over(self):
        async def answer(job):
            await self.bus.complete(TaskResult(
                task_id=job.id, worker_id="w", status="error", error="timed out after 30s"))

        result, tries = await self.dispatch(
            Task(capability="docs.write", prompt="p", timeout_s=30), answer)
        self.assertEqual(len(tries), 1)
        self.assertIn("timed out", result.error)

    async def test_an_answer_just_after_the_limit_is_still_used(self):
        async def answer(job):      # claimed late, so it finishes after the limit
            await asyncio.sleep(1.2)
            await self.bus.complete(TaskResult(task_id=job.id, worker_id="w", summary="done"))

        result, tries = await self.dispatch(
            Task(capability="docs.write", prompt="p", timeout_s=1), answer)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(tries), 1)

    async def test_no_job_is_left_marked_as_running(self):
        with patch.object(core_module, "CLAIM_GRACE_S", 0):
            result = await self.core._dispatch_now(
                Task(capability="docs.write", prompt="p", timeout_s=1, max_retries=1))
        self.assertFalse(result.ok)
        rows = self.core.state.db.execute("SELECT status FROM tasks").fetchall()
        self.assertEqual([row["status"] for row in rows], ["error", "error"])


class OwnTestsTests(unittest.IsolatedAsyncioTestCase):
    """His tester named the module after the file; the code is always `solution`."""

    async def outcome(self, tests, code="def double(x):\n    return 2 * x\n"):
        with tempfile.TemporaryDirectory() as tmp:
            track = JobTrack(Path(tmp))
            checks, problem = track.extract_checks(tests)
            self.assertEqual(problem, "")
            return await track.run(LabTask("t", "t", "t"), code, checks)

    async def test_whatever_he_calls_the_module_his_tests_find_the_code(self):
        for header, call in (
            ("from servo_converter import double", "double"),
            ("import servo_converter", "servo_converter.double"),
            ("import servo_converter as sc", "sc.double"),
            ("from .servo_converter import double", "double"),
            ("from solution import double", "double"),
        ):
            done = await self.outcome(
                f"import math\n{header}\n\ndef test_it():\n    assert {call}(2) == math.floor(4.5)\n")
            self.assertTrue(done.passed, (header, done.errors))

    async def job(self, code, budget):
        async def ask(prompt, role):
            return {"planner": "double(x): returns 2 * x", "writer": code, "fixer": code,
                    "tester": "from solution import double\n\ndef test_it():\n    assert double(2) == 5\n",
                    "reviewer": '{"cause": "the test is wrong", "fix": "", "own_check_wrong": true}'}[role]

        with tempfile.TemporaryDirectory() as tmp:
            return await run_helpers("Write double(x).", ask, "m", Path(tmp), Notebook(Path(tmp) / "nb"),
                                     budget=budget)

    async def test_a_wrong_test_dropped_on_the_last_attempt_is_not_held_against_him(self):
        report = await self.job("def double(x):\n    return 2 * x\n", budget=1)
        self.assertEqual(report.errors, [])
        self.assertFalse(report.passed_own)     # nothing of his own checked it either

    async def test_dropping_the_test_does_not_excuse_code_that_does_not_load(self):
        report = await self.job("def double(x):\n    return 2 * x\n\nraise SystemError('no')\n", budget=1)
        self.assertTrue(report.errors)

    async def test_wrong_code_still_fails(self):
        done = await self.outcome(
            "from servo_converter import double\n\ndef test_it():\n    assert double(2) == 5\n")
        self.assertFalse(done.passed)


class TestWhereTheCodeIsTests(CoreCase):
    def plan(self, workdir):
        inputs = {"command": "python3 a.py", **({"workdir": workdir} if workdir else {})}
        return planner._build([
            {"ref": "w", "capability": "code.write", "prompt": "write a"},
            {"ref": "t", "capability": "code.test", "prompt": "test a", "inputs": inputs},
        ], "p", None, ["code.write", "code.test"])[0]

    def test_a_test_with_nowhere_to_run_waits_for_the_code(self):
        for workdir in (None, "/no/such/folder"):
            write, test = self.plan(workdir)
            self.assertEqual(test.depends_on, [write.id])
        self.assertEqual(self.plan(self.tmp.name)[1].depends_on, [])

    async def test_the_card_names_the_real_folder_and_the_machine_that_has_it(self):
        folder = Path(self.tmp.name) / "made"
        folder.mkdir()
        await self.bus.heartbeat(WorkerAdvert(
            "laptop", "h", capabilities=["code.write", "code.test"]))

        async def wrote(task):
            return TaskResult(task_id=task.id, worker_id="laptop", summary="wrote",
                              artifacts=[(folder / "a.py").as_uri()])

        with patch.object(self.core, "_dispatch_now", new=wrote):
            await self.core._run_graph(self.plan("/home/user/made_up"))
        card = self.core.state.pending_actions()[0]["description"]
        self.assertIn(str(folder), card)
        self.assertNotIn("made_up", card)
        self.assertIn("laptop", card)


class LongReplyTests(unittest.TestCase):
    def test_a_reply_past_the_limit_says_so_instead_of_nothing(self):
        loop = asyncio.new_event_loop()
        import threading
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()

        class Slow:
            active_project = None

            async def converse(self, *_args, **_kwargs):
                await asyncio.sleep(2)
                return "late"

        async def bridge():
            return run_server.Bridge(Slow(), loop)

        try:
            made = asyncio.run_coroutine_threadsafe(bridge(), loop).result(5)
            with patch.object(run_server, "CHAT_TIMEOUT_S", 0.2):
                reply = made.chat("write something long", None)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
        self.assertIn("still working", reply)

    def test_the_page_waits_longer_than_the_longest_ordinary_job(self):
        self.assertGreaterEqual(run_server.CHAT_TIMEOUT_S, 1800 + core_module.CLAIM_GRACE_S)


class RestartTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Windows frees the port at once")
    def test_the_port_is_usable_right_after_he_closes(self):
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # as http.server does
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        accepted, _ = server.accept()
        accepted.close()            # the server hangs up first, as he does on exit
        client.recv(1)
        client.close()
        server.close()
        self.assertEqual(doctor.check_port("127.0.0.1", port).status, doctor.OK)

    def test_he_closes_promptly_with_a_reply_half_written(self):
        script = textwrap.dedent("""
            import asyncio, time, run_server
            async def main():
                run_server._own_worker_threads()
                asyncio.ensure_future(asyncio.to_thread(time.sleep, 60))
                await asyncio.sleep(0.2)
                await run_server._leave(patience_s=0.5)
            asyncio.run(main())
        """)
        began = time.monotonic()
        done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, timeout=40,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertLess(time.monotonic() - began, 30)


class PageTests(unittest.TestCase):
    page = (ROOT / "panel" / "index.html").read_text(encoding="utf-8")

    def test_the_join_steps_enter_the_folder_the_clone_makes(self):
        clone = re.search(r"git clone \S+/([\w.]+)\.git ?(\w*)\ncd (\w+)", self.page)
        self.assertEqual(clone.group(2) or clone.group(1), clone.group(3))

    def test_the_glow_is_dropped_when_frames_are_slow(self):
        self.assertIn("if (slowFrames >= 5) glow = false", self.page)
        self.assertRegex(self.page, r"g\.shadowBlur = glow \?")


if __name__ == "__main__":
    unittest.main()
