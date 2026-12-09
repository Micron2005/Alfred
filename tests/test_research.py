import base64
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from alfred.contracts import Task
from alfred.worker.handlers import research


class ResearchSearchTests(unittest.IsolatedAsyncioTestCase):
    def wrapped_bing_href(self, url):
        encoded = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        return (
            "https://www.bing.com/ck/a?u=a1"
            + encoded
            + "&amp;ntb=1"
        )

    def mock_client_factory(self, respond):
        real_client = httpx.AsyncClient

        def make_client(*args, **kwargs):
            return real_client(
                *args,
                transport=httpx.MockTransport(respond),
                **kwargs,
            )

        return patch.object(
            research.httpx, "AsyncClient", side_effect=make_client)

    async def test_duckduckgo_bot_check_falls_back_to_bing(self):
        target = "https://example.com/penalty"
        href = self.wrapped_bing_href(target)
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host == "html.duckduckgo.com":
                return httpx.Response(
                    202, text='<div class="anomaly-modal">Anomaly</div>')
            if request.url.host == "www.bing.com":
                return httpx.Response(
                    200,
                    text=f'<li class="b_algo"><h2><a href="{href}">Result</a></h2></li>',
                )
            if request.url.host == "example.com":
                return httpx.Response(
                    200,
                    text="<html><body>Source text.</body></html>",
                    headers={"content-type": "text/html"},
                )
            raise AssertionError(f"unexpected request to {request.url}")

        with tempfile.TemporaryDirectory() as directory:
            task = Task(
                capability="research.web",
                prompt="Find arguments for and against the death penalty.",
                inputs={"query": "death penalty arguments"},
            )
            with (
                self.mock_client_factory(respond),
                patch.object(
                    research.llm, "complete", new_callable=AsyncMock,
                    return_value="Findings.",
                ) as complete,
            ):
                result = await research.research_web(
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(result.data["engine"], "bing")
        self.assertEqual(result.data["fetched"], [target])
        self.assertIn("bot check", result.data["errors"][0])
        self.assertEqual(
            [request.url.host for request in requests],
            ["html.duckduckgo.com", "www.bing.com", "example.com"],
        )
        complete.assert_awaited_once()

    async def test_bing_decodes_wrapped_result_urls(self):
        target = "https://en.wikipedia.org/wiki/Capital_punishment"
        href = self.wrapped_bing_href(target)
        real_client = httpx.AsyncClient

        async with real_client(transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                text=(
                    f'<li class="b_algo"><h2><a href="{href}">Result</a></h2></li>'
                    '<li class="b_algo"><h2><a href="https://www.microsoft.com/">'
                    "Microsoft</a></h2></li>"
                ),
            )
        )) as client:
            urls = await research._bing(client, "capital punishment")

        self.assertEqual(urls, [target])

    async def test_all_search_engines_fail_with_explicit_no_lookup_message(self):
        task = Task(
            capability="research.web",
            prompt="Find something.",
            inputs={"query": "something"},
        )
        with (
            patch.object(
                research, "_searxng", new_callable=AsyncMock,
                side_effect=RuntimeError("unavailable"),
            ),
            patch.object(
                research, "_duckduckgo", new_callable=AsyncMock,
                side_effect=RuntimeError(
                    "DuckDuckGo answered with a bot check instead of results"),
            ),
            patch.object(
                research, "_bing", new_callable=AsyncMock,
                side_effect=RuntimeError("Bing returned no results"),
            ),
            patch.object(
                research.llm, "complete", new_callable=AsyncMock,
            ) as complete,
        ):
            result = await research.research_web(
                task,
                {
                    "core": {"artifact_dir": tempfile.gettempdir()},
                    "research": {"searxng_url": "https://searx.example"},
                },
            )

        self.assertFalse(result.ok)
        self.assertIn("searxng", result.error.casefold())
        self.assertIn("duckduckgo", result.error.casefold())
        self.assertIn("bing", result.error.casefold())
        self.assertIn("Nothing was looked up.", result.error)
        complete.assert_not_awaited()

    async def test_no_fetched_pages_fails_without_calling_model(self):
        urls = [
            "https://one.example/a",
            "https://two.example/b",
            "https://three.example/c",
            "https://four.example/d",
        ]
        task = Task(
            capability="research.web",
            prompt="Summarize these pages.",
            inputs={"urls": urls},
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            self.mock_client_factory(
                lambda request: httpx.Response(503, request=request)
            ),
            patch.object(
                research.llm, "complete", new_callable=AsyncMock,
            ) as complete,
        ):
            result = await research.research_web(
                task, {"core": {"artifact_dir": directory}})

        self.assertFalse(result.ok)
        self.assertIn(
            "Found results but couldn't open any of them:", result.error)
        self.assertIn(urls[0], result.error)
        self.assertIn(urls[2], result.error)
        self.assertNotIn(urls[3], result.error)
        complete.assert_not_awaited()
