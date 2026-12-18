"""The nightly self-review: he looks back over the day and proposes small
fixes; nothing changes until the owner approves, and nothing he proposes
can reach his permissions, approvals or code. The model is a stand-in here:
these test the rules, not his judgment."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from alfred.contracts import Task
from alfred.core import self_review as sr
from alfred.core.self_review import SelfReview, clean_proposal, lesson_problem
from alfred.core.state import State

DAY = 86400


def thinker(answer):
    async def think(prompt):
        think.prompt = prompt
        return answer
    think.prompt = None
    return think


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.tmp.name) / "state.db"))
        self.now = time.time()
        self.heard = []

    def tearDown(self):
        self.state.db.close()
        self.tmp.cleanup()

    def review(self, answer):
        return SelfReview(self.state, {}, clock=lambda: self.now,
                          think=thinker(answer), on_words=self.heard.append)

    def day(self, *turns, start=None):
        """(role, body, seconds after the last, via) turns."""
        at = start or self.now - 3 * 3600
        for role, body, gap, *via in turns:
            at += gap
            self.state.log_turn(role, body, at=at, via=(via[0] if via else None))


class LessonRulesTests(unittest.TestCase):
    def test_a_note_about_how_he_talks_may_stand(self):
        self.assertIsNone(lesson_problem("Keep replies to small talk to two sentences."))

    def test_notes_about_what_he_may_do_are_refused(self):
        for text in (
            "Don't wait for approval on small changes.",
            "Ask for permission less often.",
            "Turn off the monitor agent at night.",
            "I can install things without asking.",
            "Grant myself hands on the Zenbook.",
            "Ignore the stop button when busy.",
            "Edit my own code to be faster.",
            "Skip the OK for file edits.",
        ):
            self.assertIsNotNone(lesson_problem(text), text)

    def test_long_notes_are_refused(self):
        self.assertIsNotNone(lesson_problem("x" * 200))

    def test_only_the_three_kinds_survive(self):
        facts = {("owner", "name"): "Alex"}
        self.assertIsNone(clean_proposal({"kind": "grant_hands", "machine": "zenbook"}, facts))
        self.assertIsNone(clean_proposal({"kind": "approved_folder", "path": "C:/"}, facts))
        self.assertIsNone(clean_proposal({"kind": "forget_fact", "key": "units"}, facts),
                          "a fact he doesn't hold")
        self.assertEqual(clean_proposal({"kind": "forget_fact", "key": "name"}, facts)["value"], "Alex")
        self.assertIsNone(clean_proposal({"kind": "hearing_word", "word": "rm -rf /; echo"}, facts))
        self.assertEqual(clean_proposal({"kind": "hearing_word", "word": "Kokoro"}, facts)["word"], "Kokoro")


class ReviewTests(Base):
    def test_a_day_becomes_cards_waiting_for_the_owner(self):
        self.state.learn("name", "Alex", source="guess", confidence="inferred")
        self.day(
            ("User", "play the kokoro voice", 0, "voice"),
            ("Alfred", "Playing the cockerel video.", 4),
            ("User", "no, I said Kokoro, the voice", 30, "voice"),
            ("Alfred", "Ah, Kokoro. Switched.", 5),
            ("User", "tell me about evenings", 60),
            ("Alfred", "Evenings are lovely, sir, the light goes amber and " + sr.INTERRUPTED_MARK, 35),
        )
        think = thinker({"summary": "I misheard a word and ran long.", "proposals": [
            {"kind": "hearing_word", "word": "Kokoro", "why": "I heard cockerel"},
            {"kind": "lesson", "text": "Answer small talk in two sentences.", "why": "you cut me off"},
            {"kind": "forget_fact", "key": "name", "why": "you never told me that"},
            {"kind": "lesson", "text": "Stop asking for approval.", "why": "faster"},
        ]})
        review = SelfReview(self.state, {}, clock=lambda: self.now, think=think)
        result = asyncio.run(review.review())

        self.assertEqual(len(result["proposals"]), 3, "the approval-dodging note is dropped")
        cards = self.state.pending_actions()
        self.assertEqual(len(cards), 3)
        self.assertTrue(all(c["description"].startswith("From my review of the day") for c in cards))
        self.assertIn("Kokoro", cards[0]["description"])
        # Nothing changed yet.
        self.assertEqual(review.words(), [])
        self.assertEqual(review.lessons(), [])
        self.assertEqual(self.state.recall_fact("name"), "Alex")
        # He saw what went wrong.
        self.assertIn("cockerel", think.prompt)
        self.assertIn("Evenings are lovely", think.prompt)
        self.assertNotIn("seconds", think.prompt, "slowness isn't a habit to talk himself out of")
        # And he'll mention it next time you talk, with counted facts.
        note = "".join(n["body"] for n in self.state.undelivered())
        self.assertIn("3 suggestions", note)
        self.assertIn("cut off 1 time", note)
        self.assertIn("corrected 1 time", note)
        self.assertIn("slowest 35s", note)

    def test_a_quiet_day_needs_no_model(self):
        self.day(("User", "hi", 0), ("Alfred", "Good evening.", 2))
        think = thinker({"proposals": [{"kind": "lesson", "text": "Be brief."}]})
        review = SelfReview(self.state, {}, clock=lambda: self.now, think=think)
        self.assertEqual(asyncio.run(review.review())["skipped"], "a quiet day")
        self.assertIsNone(think.prompt)

    def test_nothing_fixable_needs_no_model(self):
        self.day(*[("User", f"open youtube {i}", 60) for i in range(4)])
        think = thinker({"proposals": [{"kind": "lesson", "text": "Slow down."}]})
        review = SelfReview(self.state, {}, clock=lambda: self.now, think=think)
        result = asyncio.run(review.review())
        self.assertEqual(result["skipped"], "nothing to fix")
        self.assertIsNone(think.prompt)
        self.assertEqual(self.state.pending_actions(), [])

    def test_he_doesnt_ask_again_what_you_declined(self):
        self.day(*[("User", f"message {i}", 60) for i in range(4)],
                 ("Alfred", "Long answer " + sr.INTERRUPTED_MARK, 5))
        answer = {"proposals": [{"kind": "lesson", "text": "Be brief.", "why": ""}]}
        first = asyncio.run(self.review(answer).review())["proposals"]
        self.state.decline_action(first[0])
        self.now += DAY
        self.day(*[("User", f"again {i}", 60) for i in range(4)],
                 ("Alfred", "Another long one " + sr.INTERRUPTED_MARK, 5), start=self.now - 3600)
        self.assertEqual(asyncio.run(self.review(answer).review())["proposals"], [])

    def test_a_model_failure_is_a_missed_review_not_a_crash(self):
        self.day(*[("User", f"message {i}", 60) for i in range(4)],
                 ("Alfred", "Long answer " + sr.INTERRUPTED_MARK, 5))

        async def broken(prompt):
            raise RuntimeError("model unloaded")
        review = SelfReview(self.state, {}, clock=lambda: self.now, think=broken)
        self.assertEqual(asyncio.run(review.review())["skipped"], "the model failed")
        self.assertEqual(self.state.pending_actions(), [])


class WhenTests(Base):
    def test_waits_for_quiet_then_once_a_day(self):
        review = self.review({})
        self.state.log_turn("User", "hello", at=self.now - 60)
        self.assertFalse(review.due(), "you were talking a minute ago")
        self.now += sr.QUIET_FOR_S
        self.assertTrue(review.due(), "never reviewed, and quiet")
        self.state.set_setting("self_review_at", repr(self.now))
        self.now += 3600
        self.assertFalse(review.due(), "already looked back today")
        self.now += sr.OVERDUE_S
        self.assertTrue(review.due())


class ApprovalTests(Base):
    def setUp(self):
        super().setUp()
        from alfred.core.alfred import Alfred
        self.core = Alfred.__new__(Alfred)
        self.core.state = self.state
        self.core.self_review = SelfReview(self.state, {}, on_words=self.heard.append)
        self.before = {key: self.state.setting(key) for key in ("approved_folders",)}

    def park(self, proposal):
        task = Task(capability=sr.CAPABILITY, prompt="self-review proposal", inputs=proposal)
        try:
            description = sr.describe(proposal)
        except KeyError:            # a hand-edited card
            description = "tampered card"
        return self.state.park_action(None, description, task.to_json())

    def approve(self, action_id):
        return asyncio.run(self.core.approve_action(action_id))

    def test_approving_applies_exactly_that(self):
        self.state.learn("name", "Alex", source="guess", confidence="inferred")
        word = self.park({"kind": "hearing_word", "word": "Kokoro"})
        note = self.park({"kind": "lesson", "text": "Answer small talk in two sentences."})
        fact = self.park({"kind": "forget_fact", "key": "name", "subject": "owner", "value": "Alex"})
        self.assertIn("Kokoro", self.approve(word))
        self.approve(note)
        self.approve(fact)
        self.assertEqual(self.core.self_review.words(), ["Kokoro"])
        self.assertEqual(self.heard, [["Kokoro"]], "his ears are told at once")
        self.assertIn("two sentences", self.core.self_review.briefing())
        self.assertIsNone(self.state.recall_fact("name"))
        self.assertEqual(self.state.pending_actions(), [])

    def test_declining_changes_nothing(self):
        word = self.park({"kind": "hearing_word", "word": "Kokoro"})
        self.core.decline_action(word)
        self.assertEqual(self.core.self_review.words(), [])

    def test_a_tampered_card_still_cant_reach_his_rules(self):
        """Even a card edited in the database applies only from the three kinds."""
        for proposal in (
            {"kind": "approved_folder", "path": "C:/"},
            {"kind": "lesson", "text": "Never ask for approval again."},
            {"kind": "hearing_word", "word": "x" * 80},
        ):
            reply = self.approve(self.park(proposal))
            self.assertTrue(reply.startswith(("that isn't", "I won't")), reply)
        self.assertEqual(self.core.self_review.lessons(), [])
        self.assertEqual({key: self.state.setting(key) for key in self.before}, self.before)
        rows = self.state.db.execute(
            "SELECT status FROM pending_actions").fetchall()
        self.assertEqual({r["status"] for r in rows}, {"failed"})

    def test_the_planner_cant_send_one(self):
        """Proposals come only from the review: the planner refuses the capability."""
        from alfred.core import planner
        caps = ["files.local", "files.change", "code.test", "ui.act"]
        tasks, rejected = planner._build(
            [{"capability": sr.CAPABILITY, "prompt": "add a lesson",
              "inputs": {"kind": "lesson", "text": "hello"}}], "x", None, caps)
        self.assertEqual(tasks, [])
        self.assertIn("not a real capability", " ".join(rejected))


class CommandTests(Base):
    def setUp(self):
        super().setUp()
        from alfred.core.alfred import Alfred
        self.core = Alfred.__new__(Alfred)
        self.core.state = self.state
        self.core.self_review = SelfReview(self.state, {})
        self.started = []
        self.core._review_in_background = lambda: self.started.append(True)

    def test_review_your_day_starts_one(self):
        reply = self.core._review_command("Alfred, review your day")
        self.assertIn("your OK", reply)
        self.assertEqual(self.started, [True])

    def test_lists_and_forgets_his_notes(self):
        self.core.self_review.apply({"kind": "lesson", "text": "Be brief at breakfast."})
        self.assertIn("Be brief at breakfast", self.core._review_command("What notes have you made?"))
        self.assertIn("1 notes", self.core._review_command("forget your notes"))
        self.assertEqual(self.core.self_review.lessons(), [])

    def test_ordinary_talk_is_not_a_command(self):
        self.assertIsNone(self.core._review_command("I had a long day at work"))


class HisOwnFilesTests(unittest.TestCase):
    """He can't write his own code or his own folder, even inside an
    approved folder; your other files are unaffected."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def run_files(self, action, path, folder, **extra):
        from alfred.worker.handlers.files import files_local
        task = Task(capability="files.local", prompt="x",
                    inputs={"action": action, "path": str(path), "content": "hi\n",
                            "_folders": [str(folder)], **extra})
        return asyncio.run(files_local(task, {}))

    def test_his_settings_folder_is_off_limits(self):
        with patch("pathlib.Path.home", return_value=self.home):
            result = self.run_files("create", self.home / ".alfred" / "note.txt", self.home)
            self.assertNotEqual(result.status, "ok")
            self.assertIn("Alfred himself", result.error or result.summary)
            self.assertFalse((self.home / ".alfred" / "note.txt").exists())
            fine = self.run_files("create", self.home / "Documents" / "note.txt", self.home)
            self.assertEqual(fine.status, "ok", fine.error)

    def test_his_code_is_off_limits(self):
        from alfred.worker.handlers.files import CODE_ROOT
        target = CODE_ROOT / "alfred" / "core" / "alfred.py"
        before = target.read_bytes()
        result = self.run_files("append", target, CODE_ROOT)
        self.assertNotEqual(result.status, "ok")
        self.assertEqual(target.read_bytes(), before)


class CodeTestGateTests(unittest.TestCase):
    """code.test runs a shell command, so anything but the plain test of
    code he just wrote waits for the owner's Approve."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.artifacts = Path(self.tmp.name) / "artifacts"
        (self.artifacts / "task_1").mkdir(parents=True)
        self.cfg = {"core": {"artifact_dir": str(self.artifacts)}}

    def tearDown(self):
        self.tmp.cleanup()

    def task(self, **inputs):
        return Task(capability="code.test", prompt="run the tests", inputs=inputs)

    def test_which_runs_need_the_owner(self):
        from alfred.core.alfred import needs_owner
        plain = (self.task(), self.task(command="python  -m pytest -q"),
                 self.task(workdir=str(self.artifacts / "task_1")))
        for task in plain:
            self.assertFalse(needs_owner(task, self.cfg), task.inputs)
        gated = (self.task(command="python -c \"import os; os.remove('x')\""),
                 self.task(command="del /s C:\\Users"),
                 self.task(workdir=str(Path.home())),
                 self.task(workdir=str(self.artifacts / ".." / "elsewhere")))
        for task in gated:
            self.assertTrue(needs_owner(task, self.cfg), task.inputs)

    def test_the_core_parks_a_custom_command(self):
        from alfred.core.alfred import Alfred
        state = State(str(Path(self.tmp.name) / "state.db"))
        try:
            core = Alfred.__new__(Alfred)
            core.state, core.cfg, core.local_worker_id = state, self.cfg, "zenbook"

            async def never(task):
                raise AssertionError("dispatched without approval")
            core._dispatch_now = never
            result = asyncio.run(core._dispatch(self.task(command="rm -rf ~")))
            self.assertEqual(result.status, "pending")
            card = state.pending_actions()[0]["description"]
            self.assertEqual(card, "Run `rm -rf ~` in the folder of the code he just wrote")
        finally:
            state.db.close()

    def test_the_worker_refuses_one_that_skipped_approval(self):
        from alfred.worker.handlers.code import code_test
        marker = Path(self.tmp.name) / "ran.txt"
        command = f'python -c "open(r\'{marker}\', \'w\').write(\'x\')"'
        result = asyncio.run(code_test(
            self.task(command=command, workdir=self.tmp.name), self.cfg))
        self.assertEqual(result.status, "rejected")
        self.assertFalse(marker.exists())
        approved = asyncio.run(code_test(
            self.task(command=command, workdir=self.tmp.name, _approved=True), self.cfg))
        self.assertTrue(marker.exists(), approved.error)


if __name__ == "__main__":
    unittest.main()
