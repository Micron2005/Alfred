import unittest

from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred


class FailedDeliverableTests(unittest.TestCase):
    def task_result(self, error):
        task = Task(capability="research.web", prompt="Research a topic.")
        result = TaskResult(
            task_id=task.id,
            worker_id="desktop",
            status="error",
            error=error,
        )
        return task, result

    def test_failed_task_error_is_appended_when_not_in_reply(self):
        task, result = self.task_result("DuckDuckGo answered with a bot check")

        reply = Alfred._attach_deliverables(
            "I found nothing.", [task], {task.id: result}, "desktop")

        self.assertIn(
            "What didn't work:\n  research.web: "
            "DuckDuckGo answered with a bot check",
            reply,
        )

    def test_failed_task_error_already_in_reply_is_not_repeated(self):
        task, result = self.task_result("DuckDuckGo answered with a bot check")

        reply = Alfred._attach_deliverables(
            "The DUCKDUCKGO answered with a bot check.", [task],
            {task.id: result}, "desktop")

        self.assertNotIn("What didn't work:", reply)
