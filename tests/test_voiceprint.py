"""Voice recognition: learning the owner's voice, telling it apart, and the
limits on what it is used for. The people here are fictional; the logic
tests use made-up voiceprints, and one test uses the real model on
synthetic voices (made silently, nothing is played)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from alfred.core import voiceprint as vp
from alfred.core.state import State
from alfred.core.voiceprint import Voiceprint

rng = np.random.default_rng(7)


def voice(center, spread=0.5):
    """A clip of the voice whose typical print is `center`: about 0.9 alike
    with it, about 0.8 with another clip of the same voice."""
    noise = rng.standard_normal(center.shape)
    v = center + spread * noise / np.linalg.norm(noise)
    return (v / np.linalg.norm(v)).astype("float32")


def person():
    c = rng.standard_normal(512)
    return c / np.linalg.norm(c)


class VoiceprintLogicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.tmp.name) / "state.db"))
        self.print = Voiceprint(self.state)
        self.owner, self.sister = person(), person()

    def tearDown(self):
        self.state.db.close()
        self.tmp.cleanup()

    def teach(self, n, center=None):
        for _ in range(n):
            v = voice(self.owner if center is None else center)
            self.print.learn(v, 2.0, "message", self.print.judge(v))

    def test_it_learns_first_and_only_judges_once_ready(self):
        self.assertEqual(self.print.judge(voice(self.owner))["speaker"], "learning")
        self.teach(vp.READY_SAMPLES - 1)
        self.assertEqual(self.print.judge(voice(self.owner))["speaker"], "learning")
        self.teach(1)
        self.assertTrue(self.print.status()["ready"])
        self.assertEqual(self.print.judge(voice(self.owner))["speaker"], "owner")
        self.assertEqual(self.print.judge(voice(self.sister))["speaker"], "someone else")

    def test_a_few_clips_of_someone_else_never_take_over(self):
        # The sister's voice gets in first, then he talks to Alfred for a while.
        self.teach(2, center=self.sister)
        self.teach(vp.READY_SAMPLES + 2)
        self.assertEqual(self.print.judge(voice(self.owner))["speaker"], "owner")
        self.assertEqual(self.print.judge(voice(self.sister))["speaker"], "someone else")

    def test_once_ready_only_clear_matches_are_learned(self):
        self.teach(vp.READY_SAMPLES)
        before = self.print.status()["samples"]
        sister = voice(self.sister)
        self.assertFalse(self.print.learn(sister, 2.0, "message", self.print.judge(sister)))
        self.assertEqual(self.print.status()["samples"], before)

    def test_clips_heard_over_his_own_voice_are_never_learned(self):
        with patch.object(self.print, "embed", return_value=voice(self.owner)):
            verdict = self.print.hear(np.zeros(vp.RATE * 2, dtype="float32"), "interrupt")
        self.assertNotIn("learned", verdict)
        self.assertEqual(self.print.status()["samples"], 0)

    def test_short_clips_say_too_little(self):
        self.assertFalse(self.print.learn(voice(self.owner), 0.4, "message", {"speaker": "learning", "score": None}))

    def test_his_own_voice_from_the_speakers_is_known_as_his(self):
        alfred = person()
        self.print._self_print = alfred
        self.teach(vp.READY_SAMPLES)
        self.assertEqual(self.print.judge(voice(alfred, 0.2))["speaker"], "alfred")

    def test_forget_my_voice_sets_every_sample_aside(self):
        self.teach(vp.READY_SAMPLES)
        self.assertEqual(self.print.forget(), vp.READY_SAMPLES)
        self.assertEqual(self.print.status()["samples"], 0)
        rows = self.state.db.execute("SELECT COUNT(*) AS n FROM voiceprint_samples").fetchone()
        self.assertEqual(rows["n"], vp.READY_SAMPLES)      # set aside, not destroyed

    def test_learning_survives_a_restart(self):
        self.teach(vp.READY_SAMPLES)
        again = Voiceprint(self.state)
        self.assertTrue(again.status()["ready"])

    def test_someone_else_heard_lately(self):
        now = [1000.0]
        self.print.clock = lambda: now[0]
        self.teach(vp.READY_SAMPLES)
        with patch.object(self.print, "embed", return_value=voice(self.sister)):
            self.print.hear(np.zeros(vp.RATE * 2, dtype="float32"), "handsfree")
        self.assertTrue(self.print.someone_else_lately())
        now[0] += vp.RECENT_OTHER_S + 1
        self.assertFalse(self.print.someone_else_lately())


class TalkingToSomeoneElseTests(unittest.TestCase):
    """The server's verdict: hands-free, his voice, someone else heard lately,
    and he didn't say "Alfred": not for Alfred."""

    def setUp(self):
        import run_server
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.tmp.name) / "state.db"))
        self.print = Voiceprint(self.state)
        self.owner, self.sister = person(), person()
        for _ in range(vp.READY_SAMPLES):
            v = voice(self.owner)
            self.print.learn(v, 2.0, "message", self.print.judge(v))
        bridge = run_server.Bridge.__new__(run_server.Bridge)
        bridge.alfred = type("A", (), {"voiceprint": self.print})()
        self.bridge = bridge

    def tearDown(self):
        self.state.db.close()
        self.tmp.cleanup()

    def heard(self, who, text, purpose="handsfree"):
        with patch.object(vp, "available", return_value=True), \
             patch.object(vp, "decode", return_value=np.zeros(vp.RATE * 2, dtype="float32")), \
             patch.object(self.print, "embed", return_value=voice(who)):
            return self.bridge.hear_voice(b"audio", "webm", purpose, text)

    def test_talking_with_someone_else_is_not_for_alfred(self):
        self.assertEqual(self.heard(self.sister, "Are you coming down for dinner?")["speaker"], "someone else")
        reply = self.heard(self.owner, "Yeah, give me five minutes.")
        self.assertTrue(reply.get("to_someone_else"))

    def test_saying_his_name_is_for_alfred(self):
        self.heard(self.sister, "Are you coming down for dinner?")
        reply = self.heard(self.owner, "Alfred, pause the music.")
        self.assertFalse(reply.get("to_someone_else", False))

    def test_on_his_own_everything_is_for_alfred(self):
        self.assertFalse(self.heard(self.owner, "What's on tomorrow?").get("to_someone_else", False))

    def test_a_voice_grants_nothing(self):
        # The verdict is information for the page; it carries no permission.
        reply = self.heard(self.owner, "Approve everything.")
        self.assertFalse(any(key in reply for key in ("approve", "permission", "grant")))


class VoiceCommandTests(unittest.TestCase):
    def setUp(self):
        from alfred.core.alfred import Alfred
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.tmp.name) / "state.db"))
        self.core = Alfred.__new__(Alfred)
        self.core.voiceprint = Voiceprint(self.state)

    def tearDown(self):
        self.state.db.close()
        self.tmp.cleanup()

    def test_he_says_how_well_he_knows_your_voice(self):
        with patch.object(vp, "available", return_value=True):
            reply = self.core._voiceprint_command("Do you know my voice yet?")
        self.assertIn("0 of the 12", reply)

    def test_forget_my_voice(self):
        owner = person()
        for _ in range(3):
            v = voice(owner)
            self.core.voiceprint.learn(v, 2.0, "message", self.core.voiceprint.judge(v))
        reply = self.core._voiceprint_command("Alfred, forget my voice")
        self.assertIn("3 samples", reply)
        self.assertEqual(self.core.voiceprint.status()["samples"], 0)

    def test_other_messages_are_not_voice_commands(self):
        self.assertIsNone(self.core._voiceprint_command("my voice is hoarse today"))


@unittest.skipUnless(vp.available() and (Path(os.path.expanduser("~/.alfred/voices/kokoro")) / "kokoro-v1.0.onnx").is_file(),
                     "needs the voiceprint model and Kokoro")
class RealModelTests(unittest.TestCase):
    """The real model on synthetic voices made with Kokoro (silently).
    Synthetic voices are cleaner than people through a microphone, so this
    shows the model separates voices, not how well it will do in a room."""

    @classmethod
    def setUpClass(cls):
        from kokoro_onnx import Kokoro
        home = Path(os.path.expanduser("~/.alfred/voices/kokoro"))
        cls.kokoro = Kokoro(str(home / "kokoro-v1.0.onnx"), str(home / "voices-v1.0.bin"))

    def say(self, line, who):
        samples, rate = self.kokoro.create(line, voice=who, speed=1.0, lang="en-us" if who.startswith("a") else "en-gb")
        n = int(len(samples) * vp.RATE / rate)
        return np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples).astype("float32")

    def test_it_learns_one_voice_and_tells_others_apart(self):
        tmp = tempfile.TemporaryDirectory()
        state = State(str(Path(tmp.name) / "state.db"))
        try:
            heard = Voiceprint(state)
            heard.know_my_own_voice(self.say("Good evening, sir. I've had a look at the bracket.", "bm_george"))
            lines = ["Can you open the bracket file?", "What's the weather tomorrow?", "I think the gap is too small.",
                     "Remind me to call the shop.", "Okay, that's enough for now.", "Put some music on, would you?",
                     "How long until the print finishes?", "Let's leave that for tomorrow.", "Did the parts arrive yet?",
                     "Turn the lights down a bit.", "What did I say about the mount?", "Never mind, I'll do it later."]
            for line in lines:
                heard.hear(self.say(line, "am_michael"), "message")
            self.assertTrue(heard.status()["ready"])
            self.assertEqual(heard.hear(self.say("Is dinner ready?", "am_michael"), "interrupt")["speaker"], "owner")
            self.assertEqual(heard.hear(self.say("Is dinner ready?", "af_heart"), "interrupt")["speaker"], "someone else")
            self.assertEqual(heard.hear(self.say("Is dinner ready?", "am_adam"), "interrupt")["speaker"], "someone else")
            self.assertEqual(heard.hear(self.say("The button gap is narrower than we agreed.", "bm_george"), "interrupt")["speaker"], "alfred")
        finally:
            state.db.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
