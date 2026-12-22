"""The quantum half: what starts a job, what a job may cost, and never passing
a rehearsal off as the real thing. No quantum library or network needed."""

import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import check_coding
import check_hybrid
from alfred import doctor, llm, quantum, quantum_choice
from alfred.cadlab.coding import CodingTrack
from alfred.bus.local import LocalBus
from alfred.contracts import Task
from alfred.core import planner
from alfred.core.alfred import Alfred
from alfred.worker.handlers.quantum import quantum_run


class Data:
    def __init__(self, shots):
        self.meas = self
        self.shots = shots

    def get_bitstrings(self):
        return self.shots

    def get_counts(self):
        return {s: self.shots.count(s) for s in set(self.shots)}


class Job:
    """Stands in for an IBM job."""

    def __init__(self, results, states=("DONE",), usage=2.0, job_id="d1abc"):
        self.results, self.states, self.used, self.id = results, list(states), usage, job_id

    def job_id(self):
        return self.id

    def status(self):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def usage(self):
        return self.used

    def error_message(self):
        return "calibration lost"

    def result(self):
        class R:
            def __init__(self, shots):
                self.data = Data(shots)
        return [R(shots) for shots in self.results]


def shots(*numbers):
    return [f"{n:016b}" for n in numbers]


class QuantumCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cfg = {
            "core": {"state_db": str(self.base / "state.db"), "model": "big",
                     "ollama_url": "http://127.0.0.1:9", "runs_on": "a rented GPU"},
            "worker": {"id": "pc"}, "sight": {"enabled": False},
            "presence": {"enabled": False},
            "quantum": {"enabled": True, "mode": "ibm", "dir": str(self.base / "q"),
                        "wait_s": 0},
        }

    def submit(self, job, machine="ibm_kingston"):
        patcher = patch.object(quantum, "_submit", return_value=(job, machine))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def fill(self, mode="ibm", job_id="d1abc", numbers=(0, 1, 0, 2, 0, 3, 0, 4)):
        self.cfg["quantum"]["mode"] = mode
        self.submit(Job([shots(*numbers)], job_id=job_id))
        return quantum.run(self.cfg, "refill")


class Requests(unittest.TestCase):
    def test_asks_that_start_something(self):
        for said, want in {
            "flip a quantum coin": {"action": "pick", "options": ["heads", "tails"]},
            "Prove your quantum half is real.": {"action": "proof"},
            "run the quantum proof": {"action": "proof"},
            "refill your quantum numbers": {"action": "refill"},
            "quantum status": {"action": "status"},
            "Is the quantum job done yet?": {"action": "status"},
        }.items():
            self.assertEqual(quantum.request(said), want, said)

    def test_talk_about_quantum_never_spends_time(self):
        for said in (
            "what is a quantum computer?", "find videos about quantum computers",
            "how do I prove quantum theory is real", "write a test for quantum.py",
            "should I ask the quantum computer to pick my lunch",
            "why did the quantum computer pick tacos", "pick tacos or pizza",
        ):
            self.assertIsNone(quantum.request(said), said)


class Measurements(unittest.TestCase):
    def test_seeds_fit_and_come_from_the_shots(self):
        self.assertEqual(quantum.to_seeds(shots(1, 3, 5, 5)), [2 << 16])
        self.assertLess(max(quantum.to_seeds(shots(65535, 0) * 4)), 2 ** 31)

    def test_pick_is_even_and_skips_the_ragged_end(self):
        # 65535 is past the last full round of three, so the next number counts.
        self.assertEqual(quantum.to_pick(shots(65535, 0, 4, 0), ["a", "b", "c"]), "b")

    def test_bell_score(self):
        strong = {"00": 427, "11": 427, "01": 73, "10": 73}
        weak = {"00": 73, "11": 73, "01": 427, "10": 427}
        got = quantum.to_chsh([strong, strong, strong, weak])
        self.assertAlmostEqual(got["s"], 2.83, places=2)
        self.assertGreater(got["s"] - 3 * got["error"], 2)

    def test_a_weak_bell_score_is_not_called_proof(self):
        record = {"action": "proof", "state": "done", "result": {"s": 2.05, "error": 0.05}}
        self.assertIn("does not show entanglement", quantum.describe(record))


class Jobs(QuantumCase):
    def test_a_real_job_reports_machine_job_and_time(self):
        record = self.fill()
        self.assertEqual(record["state"], "done")
        said = quantum.receipt(record)
        for part in ("Real quantum computer", "ibm_kingston", "d1abc", "2 s"):
            self.assertIn(part, said)

    def test_a_rehearsal_says_so_everywhere(self):
        record = self.fill("simulator")
        self.assertIn("not a real quantum computer", quantum.receipt(record))
        self.assertIn("not a real quantum computer", quantum.status(self.cfg))
        self.assertIn("not a real quantum computer", quantum.about(self.cfg))

    def test_rehearsal_seeds_are_never_used_for_real(self):
        self.fill("simulator")
        self.cfg["quantum"]["mode"] = "ibm"
        self.assertIsNone(quantum.next_seed(self.cfg))

    def test_seeds_are_used_once_then_run_out(self):
        self.fill()
        self.assertEqual([quantum.next_seed(self.cfg) for _ in range(3)],
                         [(1 << 16) | 2, (3 << 16) | 4, None])
        self.assertEqual(quantum.seeds_left(quantum.settings(self.cfg)), (0, 2))

    def test_a_queued_job_is_kept_and_collected_later(self):
        submit = self.submit(Job([shots(1, 0, 0, 0)], states=["QUEUED"]))
        record = quantum.run(self.cfg, "pick", ["a", "b"])
        self.assertEqual(record["state"], "waiting")
        self.assertIn("no answer yet", quantum.describe(record))

        class Service:
            def job(self, _id):
                return Job([shots(1, 0, 0, 0)])
        with patch.object(quantum, "_service", return_value=Service()):
            finished = quantum.collect(self.cfg)
            self.assertEqual(finished[0]["result"], {"pick": "b"})
            self.assertEqual(quantum.collect(self.cfg), [])
        self.assertEqual(submit.call_count, 1)

    def test_the_budget_stops_new_jobs(self):
        self.cfg["quantum"].update(budget_s=40, max_job_s=30)
        submit = self.submit(Job([shots(1, 0)], usage=None))
        quantum.run(self.cfg, "pick", ["a", "b"])  # unreported use counts in full
        with self.assertRaisesRegex(quantum.QuantumError, "didn't send another job"):
            quantum.run(self.cfg, "pick", ["a", "b"])
        self.assertEqual(submit.call_count, 1)

    def test_time_is_set_aside_before_sending(self):
        self.cfg["quantum"].update(budget_s=40, max_job_s=30)
        tried = []

        def submit(*_):  # a second job, asked for while the first is being sent
            tried.append(1)
            with self.assertRaisesRegex(quantum.QuantumError, "didn't send another job"):
                quantum.run(self.cfg, "proof")
            raise OSError("no network")
        with patch.object(quantum, "_submit", submit), self.assertRaises(quantum.QuantumError):
            quantum.run(self.cfg, "pick", ["a", "b"])
        self.assertEqual(len(tried), 1)
        self.assertEqual(quantum.used_s(quantum.settings(self.cfg)), 0, "handed back")

    def test_a_cancelled_job_counts_unless_it_never_started(self):
        s = quantum.settings(self.cfg)
        for state, used in (("QUEUED", 0.0), ("RUNNING", None)):
            job = Job([], states=[state], usage=0)
            job.cancel = lambda: None
            record = {"job_id": state, "action": "choose", "mode": "ibm", "at": time.time(),
                      "state": "waiting", "qpu_s": None}
            self.assertEqual(quantum._drop(s, record, job)["qpu_s"], used)
        self.assertEqual(quantum.used_s(s), s["max_job_s"])

    def test_old_use_stops_counting(self):
        self.submit(Job([shots(1, 0)], usage=400))
        quantum.run(self.cfg, "pick", ["a", "b"])
        s = quantum.settings(self.cfg)
        self.assertEqual(quantum.used_s(s), 400)
        with patch.object(time, "time", return_value=time.time() + 29 * 86400):
            self.assertEqual(quantum.used_s(s), 0)

    async def test_failures_are_refusals_so_nothing_is_sent_twice(self):
        self.submit(Job([], states=["ERROR"]))
        result = await quantum_run(
            Task(capability="quantum.run", prompt="", inputs={"action": "proof"}), self.cfg)
        self.assertEqual(result.status, "rejected")
        self.assertIn("calibration lost", result.error)

    async def test_a_waiting_job_is_not_verified(self):
        self.submit(Job([], states=["QUEUED"]))
        task = Task(capability="quantum.run", prompt="", inputs={"action": "proof"})
        _, note = planner.verify(task, await quantum_run(task, self.cfg))
        self.assertIn("NOT DONE", note)


    async def test_a_plan_can_never_send_a_job(self):
        seen = []

        async def complete_json(prompt, *_a, **_kw):
            seen.append(prompt)
            return {"tasks": []}
        with patch.object(llm, "complete_json", complete_json):
            await planner.plan("run a Bell test", "", self.cfg, None,
                               available=["quantum.run", "docs.write"])
        self.assertNotIn("quantum.run", seen[0])


class Speaking(QuantumCase):
    def core(self):
        core = Alfred(LocalBus(), self.cfg)
        self.addCleanup(core.state.db.close)
        return core

    def test_seed_reaches_the_model(self):
        _, payload, _, _ = llm._ollama("hi", "", "m", {"seed": 7}, 5, False)
        self.assertEqual(payload["options"]["seed"], 7)
        _, payload, _, _ = llm._ollama("hi", "", "m", {}, 5, False)
        self.assertNotIn("seed", payload["options"])

    async def test_each_reply_takes_the_next_quantum_number(self):
        self.fill()
        core, seen = self.core(), []

        async def complete(prompt, cfg, **_kw):
            seen.append((cfg["core"].get("seed"), prompt))
            return "Evening."
        with patch.object(llm, "complete", complete):
            for _ in range(3):
                await core._speak("hello", "", "", [])
        self.assertEqual([s for s, _ in seen], [(1 << 16) | 2, (3 << 16) | 4, None])
        self.assertIn("does not run your mind", seen[0][1])

    async def test_an_ordinary_alfred_is_unchanged(self):
        self.cfg.pop("quantum")
        core, seen = self.core(), []

        async def complete(prompt, cfg, **_kw):
            seen.append((cfg, prompt))
            return "Evening."
        with patch.object(llm, "complete", complete):
            await core._speak("hello", "", "", [])
        self.assertIs(seen[0][0], core.cfg)
        self.assertNotIn("quantum", seen[0][1])

    async def test_a_coin_runs_once_and_shows_its_receipt(self):
        submit = self.submit(Job([shots(1, 0)]))
        core = self.core()

        async def run_graph(tasks, _offline):
            self.assertEqual((tasks[0].max_retries, tasks[0].target), (0, "pc"))
            return {tasks[0].id: await quantum_run(tasks[0], self.cfg)}
        with patch.object(core, "_run_graph", run_graph), \
                patch.object(core, "_machine_context", AsyncMock(return_value=("", []))), \
                patch.object(core, "_route_tasks", AsyncMock(return_value=None)), \
                patch.object(core, "_learn_in_background"), \
                patch.object(planner, "plan", AsyncMock()) as plan, \
                patch.object(llm, "complete", AsyncMock(return_value="Tails it is.")):
            reply = await core.converse("flip a quantum coin")
        self.assertIn("Tails it is.", reply)
        self.assertIn("ibm_kingston, job d1abc", reply)
        plan.assert_not_called()
        self.assertEqual(submit.call_count, 1)


def framed(**changes):
    """What the model hands back for a question with a choice in it."""
    return {"choice": True, "goal": "earn more", "goal_chance": 1, "how_many": 2,
            "limit": {"amount": 250, "unit": "$"},
            "options": [
                {"name": "Flip furniture", "cost": 150, "payoff": 5, "chance": 60, "why": "local"},
                {"name": "Build a small app", "cost": 100, "payoff": 8, "chance": 30, "why": "scales"},
                {"name": "Buy lottery tickets", "cost": 200, "payoff": 10, "chance": 1, "why": "no"},
                {"name": "Rent a shop", "cost": 5000, "payoff": 9, "chance": 40, "why": "too dear"}],
            "clashes": [], "boosts": [], **changes}


def energy_of(terms, bits):
    return sum(w * (-1) ** sum(bits >> q & 1 for q in qs) for qs, w in terms.items())


class Choices(unittest.TestCase):
    def test_which_messages_are_looked_at(self):
        for said in ("what's the best way to learn welding", "should I buy the red bike or the blue one",
                     "how can you make me $500,000 in 6 months on $250"):
            self.assertTrue(quantum_choice.asks(said), said)
        for said in ("good morning", "open Spotify", "what time is it in Tokyo right now"):
            self.assertFalse(quantum_choice.asks(said), said)
        self.assertEqual(quantum_choice.told("Alfred, ask the quantum computer to pick tacos or pizza"),
                         "pick tacos or pizza")
        self.assertIsNone(quantum_choice.told("should I ask the quantum computer to pick my lunch"))

    def test_framing_is_checked(self):
        p = quantum_choice.problem(framed(), "I have $250")
        self.assertEqual([o["name"] for o in p["options"]],
                         ["Flip furniture", "Build a small app", "Buy lottery tickets"])
        # A limit he never gave is dropped, so nothing is ruled out by it.
        self.assertIsNone(quantum_choice.problem(framed(), "I have some money")["limit"])
        self.assertTrue(quantum_choice.asks("Which is best?"))
        for said in ("under two hundred and fifty dollars", "for free please"):
            self.assertEqual(quantum_choice.problem(framed(), said)["limit"], 250, said)
        nothing = framed(how_many=2, limit={"amount": 0, "unit": "$"})
        self.assertIsNone(quantum_choice.problem(nothing, "I can't spend, I'm broke"))
        nothing["options"] += [{"name": n, "cost": 0, "payoff": 5, "chance": c}
                               for n, c in (("Walk", 50), ("Read", 60))]
        p = quantum_choice.problem(nothing, "I can't spend, I'm broke")
        self.assertEqual((p["limit"], len(p["options"])), (0, 2))
        self.assertTrue(quantum_choice.ising(p))
        for bad in ({"choice": False}, None, [], framed(options=[]), framed(options="x"),
                    framed(options=[{"name": "only one", "payoff": 5, "chance": 5}])):
            self.assertIsNone(quantum_choice.problem(bad, "$250"))

    def test_best_mix_keeps_the_limits(self):
        p = quantum_choice.problem(framed(), "$250")
        self.assertEqual(quantum_choice.best(p), (0, 1))
        clash = framed(clashes=[["flip furniture", "build a small app"]])
        self.assertEqual(quantum_choice.best(quantum_choice.problem(clash, "$250")), (0,))

    def test_lowest_energy_is_a_good_mix(self):
        """What the qubits are asked to minimise really is the owner's question."""
        rng, close = random.Random(4), 0
        for _ in range(60):
            p = quantum_choice.problem(framed(how_many=rng.randint(2, 3), options=[
                {"name": f"o{i}", "cost": rng.choice([0, 50, 100, 200]), "payoff": rng.randint(1, 10),
                 "chance": rng.randint(5, 95)} for i in range(5)]), "$250")
            terms = quantum_choice.ising(p)

            def energy(mix):
                return energy_of(terms, quantum_choice._bits(p, mix))
            fits = [m for m in quantum_choice.mixes(p) if quantum_choice.score(p, m) is not None]
            low = min(fits, key=energy)
            close += quantum_choice.score(p, low) >= 0.9 * quantum_choice.score(p, quantum_choice.best(p))
        self.assertGreater(close, 48)

    def test_one_answer_the_lowest_energy_is_the_best(self):
        options = [{"name": f"o{i}", "payoff": pay, "chance": 50} for i, pay in enumerate((3, 9, 2, 5, 8))]
        p = quantum_choice.problem(framed(how_many=1, limit=None, options=options), "which one")
        self.assertEqual(quantum_choice.qubits(p), 3)
        terms = quantum_choice.ising(p)
        low = min(range(8), key=lambda bits: energy_of(terms, bits))
        self.assertEqual(low, 1)
        got = quantum_choice.read(p, {"001": 60, "100": 30, "111": 99})  # 7 is no option at all
        self.assertEqual((got["quantum"], got["agrees"]), ([1], True))

    def test_reading_says_when_the_quantum_pick_was_not_best(self):
        p = quantum_choice.problem(framed(), "$250")
        # Rightmost bit is the first option; 111 costs too much and is ignored.
        right = quantum_choice.read(p, {"011": 700, "111": 900, "001": 400})
        self.assertEqual((right["quantum"], right["agrees"]), ([0, 1], True))
        self.assertIn("agrees", quantum_choice.receipt(p, right))
        wrong = quantum_choice.read(p, {"100": 900, "011": 700})
        self.assertEqual((wrong["quantum"], wrong["best"], wrong["agrees"]), ([2], [0, 1], False))
        self.assertIn("found a better one", quantum_choice.receipt(p, wrong))
        self.assertIsNone(quantum_choice.read(p, {"000": 5, "111": 5})["quantum"])


class Choosing(QuantumCase):
    """A question with a choice in it, all the way to the reply."""

    async def ask(self, job, framing=None, said="how can you make me rich on $250"):
        self.submitted = self.submit(job)
        core = Alfred(LocalBus(), self.cfg)
        self.addCleanup(core.state.db.close)
        self.prompts = []

        async def complete(prompt, _cfg, json_mode=False, **_kw):
            self.prompts.append(prompt)
            return json.dumps(framing or framed()) if json_mode else "Here is the plan."
        with patch.object(core, "_machine_context", AsyncMock(return_value=("", []))), \
                patch.object(core, "_learn_in_background"), \
                patch.object(planner, "plan", AsyncMock(return_value=[])), \
                patch.object(llm, "complete", complete):
            reply = await core.converse(said)
        return reply, core.take_hybrid_card()

    async def test_the_quantum_pick_is_used_and_shown(self):
        reply, card = await self.ask(Job([["011"] * 9 + ["001"] * 3]))
        self.assertIn("Quantum pick: Flip furniture + Build a small app (9 of 12", reply)
        self.assertIn("ibm_kingston, job d1abc", reply)
        self.assertIn("nothing has been bought", self.prompts[-1])
        self.assertIn("1%", self.prompts[-1])
        self.assertEqual([o["used"] for o in card["options"]], [True, True, False])
        self.assertEqual((card["measured"][0]["pick"], card["agrees"], card["rehearsal"]),
                         (True, True, False))

    async def test_a_wrong_pick_is_replaced_out_loud(self):
        reply, card = await self.ask(Job([["100"] * 9 + ["011"] * 3]))
        self.assertIn("An ordinary check found a better one, so I used that: Flip", reply)
        self.assertFalse(card["agrees"])
        self.assertEqual([o["used"] for o in card["options"]], [True, True, False])

    async def test_a_queue_too_long_falls_back_and_takes_the_job_out(self):
        self.cfg["quantum"]["choice_wait_s"] = 0
        job = Job([], states=["QUEUED"], usage=0)
        job.cancel = lambda: setattr(job, "gone", True)
        reply, card = await self.ask(job)
        self.assertTrue(job.gone)
        self.assertIn("Picked the ordinary way, not by the quantum computer", reply)
        self.assertNotIn("measured", card)
        self.assertFalse(card["rehearsal"])

    async def test_a_question_without_a_choice_spends_nothing(self):
        reply, card = await self.ask(Job([["01"]]), {"choice": False},
                                     "which planet is the biggest one")
        self.assertNotIn("uantum", reply)
        self.submitted.assert_not_called()
        self.assertIsNone(card)


class Coding(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_hidden_tests_decide(self):
        good = (Path(__file__).parent / "cadlab_reference/expr.py").read_text(encoding="utf-8")
        problem = next(t for t in CodingTrack(".").tasks() if t.id == "expr")
        for code, works in ((good, True), ("def evaluate(expression):\n    return 1.0\n", False)):
            async def complete(prompt, _cfg, model=None, json_mode=False, **_kw):
                return "{}" if json_mode else code
            with tempfile.TemporaryDirectory() as tmp, patch.object(llm, "complete", complete):
                cfg = {"core": {"model": "m"}, "worker": {}}
                rows = await check_coding.side("x", cfg, [problem], Path(tmp))
            self.assertEqual(rows[0]["works"], works, rows)
            self.assertGreater(rows[0]["tests"], 3)

    def test_speed_comes_from_ollamas_counters(self):
        core = {"model": "m-speed", "ollama_url": "http://x"}
        llm._count("http://x/api/generate", "m-speed", {"eval_count": 30, "eval_duration": 2e9})
        llm._count("http://x/api/generate", "m-speed", {"response": "no counters"})
        self.assertEqual(llm.written(core), (30, 2.0))


class Readiness(QuantumCase):
    def test_doctor_is_silent_without_a_quantum_half(self):
        self.assertEqual(doctor.check_quantum({"core": {}}), [])

    def test_doctor_calls_a_rehearsal_a_rehearsal(self):
        self.cfg["quantum"]["mode"] = "simulator"
        with patch.object(doctor, "_present", return_value=True):
            checks = doctor.check_quantum(self.cfg)
        self.assertIn("rehearsal", checks[0].detail)
        self.assertEqual(checks[-1].status, doctor.WARN)

    def test_a_model_spilling_off_the_gpu_fails(self):
        for vram, want in ((40, doctor.OK), (30, doctor.FAIL)):
            answer = {"models": [{"name": "big:70b", "size": 40e9, "size_vram": vram * 1e9}]}
            with patch.object(check_hybrid, "_call", return_value=answer):
                self.assertEqual(check_hybrid.on_gpu("http://x", "big:70b").status, want)

    def test_hybrid_config_is_a_rehearsal_until_changed(self):
        import tomllib
        root = Path(__file__).resolve().parent.parent
        cfg = tomllib.loads((root / "configs/hybrid.toml").read_text(encoding="utf-8"))
        self.assertEqual(quantum.settings(cfg)["mode"], "simulator")
        self.assertIn("127.0.0.1", cfg["core"]["ollama_url"])
        self.assertIn(cfg["core"]["model"], (root / "gpu_box.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
