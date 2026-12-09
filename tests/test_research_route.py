import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred, _research_query


NO_TOOL_INSTRUCTION = (
    "No tool ran for this message: nothing was searched, opened, played or "
    "saved. Don't say you will look something up or that you are checking; "
    "if he wants that, say plainly you haven't."
)


class ResearchRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "research-route-test"},
            "sight": {"enabled": False},
            "presence": {"enabled": False},
        })
        self.dispatched = []

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def _run(self, tasks, _offline):
        self.dispatched = list(tasks)
        records = []
        checked = []
        for task in tasks:
            result = TaskResult(
                task_id=task.id,
                worker_id="research-route-test",
                status="done",
                summary="Finished.",
                data={},
            )
            records.append((task, result, "done"))
            checked.append(f"[{task.capability}] done\nFinished.")
        return records, checked

    @contextmanager
    def _mock_conversation(self, planned_tasks, *, available=("research.web",)):
        with ExitStack() as stack:
            plan = stack.enter_context(patch(
                "alfred.core.alfred.planner.plan",
                new_callable=AsyncMock,
                return_value=planned_tasks,
            ))
            stack.enter_context(patch.object(
                self.core, "_network_capabilities",
                new_callable=AsyncMock, return_value=list(available)))
            stack.enter_context(patch.object(
                self.core, "_offline_hands",
                new_callable=AsyncMock, return_value={}))
            stack.enter_context(patch.object(
                self.core, "_machine_context",
                new_callable=AsyncMock, return_value=("", [])))
            stack.enter_context(patch.object(
                self.core, "_route_tasks",
                new_callable=AsyncMock, return_value=None))
            run = stack.enter_context(patch.object(
                self.core, "_run_and_check", new_callable=AsyncMock,
                side_effect=self._run))
            stack.enter_context(patch.object(
                self.core, "_learn_in_background"))
            yield plan, run

    async def test_empty_plan_falls_back_to_clean_research_query(self):
        message = (
            "Look up the main arguments for and against the death penalty "
            "and give me links."
        )
        with (
            self._mock_conversation([]) as (plan, run),
            patch(
                "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                return_value="Here are the results.",
            ),
        ):
            await self.core.converse(message)

        plan.assert_awaited_once()
        run.assert_awaited_once()
        self.assertEqual(len(self.dispatched), 1)
        task = self.dispatched[0]
        self.assertEqual(task.capability, "research.web")
        self.assertEqual(task.prompt, message)
        self.assertEqual(
            task.inputs["query"],
            "the main arguments for and against the death penalty",
        )

    def test_research_query_strips_wrappers_and_link_requests(self):
        self.assertEqual(
            _research_query(
                "Look up the main arguments for and against the death penalty "
                "and give me links."
            ),
            "the main arguments for and against the death penalty",
        )
        self.assertEqual(
            _research_query(
                "Please could you find me articles about climate change "
                "and show me some links."
            ),
            "climate change",
        )
        self.assertEqual(
            _research_query(
                "Could you search online for the next Artemis launch with sources."
            ),
            "the next Artemis launch",
        )
        self.assertEqual(_research_query("please look up "), "please look up ")

    async def test_hello_does_not_trigger_research_fallback(self):
        with (
            self._mock_conversation([]) as (plan, run),
            patch(
                "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                return_value="Hello.",
            ) as complete,
        ):
            await self.core.converse("hello there")

        plan.assert_awaited_once()
        run.assert_not_awaited()
        self.assertEqual(self.dispatched, [])
        self.assertIn(NO_TOOL_INSTRUCTION, complete.await_args.args[0])

    async def test_research_status_question_does_not_trigger_fallback(self):
        with (
            self._mock_conversation([]) as (plan, run),
            patch(
                "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                return_value="It's going well.",
            ),
        ):
            await self.core.converse("how's the research going?")

        plan.assert_awaited_once()
        run.assert_not_awaited()
        self.assertEqual(self.dispatched, [])

    async def test_no_tool_instruction_is_absent_when_a_task_ran(self):
        task = Task(
            capability="research.web",
            prompt="Research the topic.",
            inputs={"query": "the topic"},
        )
        with (
            self._mock_conversation([task]) as (_, run),
            patch(
                "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                return_value="Here are the results.",
            ) as complete,
        ):
            await self.core.converse("Research the topic.")

        run.assert_awaited_once()
        self.assertNotIn(NO_TOOL_INSTRUCTION, complete.await_args.args[0])
