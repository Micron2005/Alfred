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
                    text=(
                        f'<li class="b_algo"><h2><a href="{href}">'
                        "Death penalty arguments</a></h2></li>"
                    ),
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

    async def test_duckduckgo_returns_titles_with_urls(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                text=(
                    '<a class="result__a" '
                    'href="https://example.com/research">'
                    "A <strong>useful</strong> result &amp; guide</a>"
                ),
                request=request,
            )
        )) as client:
            results = await research._duckduckgo(client, "useful research")

        self.assertEqual(
            results,
            [("https://example.com/research", "A useful result & guide")],
        )

    async def test_searxng_returns_titles_with_urls(self):
        target = "https://example.com/death-penalty"

        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"results": [
                    {"url": target, "title": "Death penalty arguments"},
                    {"url": "https://example.com/other"},
                ]},
                request=request,
            )
        )) as client:
            results = await research._searxng(
                client, "https://searx.example", "death penalty arguments")

        self.assertEqual(
            results,
            [
                (target, "Death penalty arguments"),
                ("https://example.com/other", ""),
            ],
        )

    async def test_searxng_titles_are_used_for_relevance(self):
        target = "https://example.com/article"
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host == "searx.example":
                return httpx.Response(
                    200,
                    json={"results": [{
                        "url": target,
                        "title": "Death penalty arguments",
                    }]},
                    request=request,
                )
            if request.url.host == "example.com":
                return httpx.Response(
                    200,
                    text="<html><body>Source text.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt="Find death penalty arguments.",
            inputs={"query": "death penalty arguments"},
        )
        with tempfile.TemporaryDirectory() as directory:
            with (
                self.mock_client_factory(respond),
                patch.object(
                    research.llm, "complete", new_callable=AsyncMock,
                    return_value="Findings.",
                ),
            ):
                result = await research.research_web(
                    task,
                    {
                        "core": {"artifact_dir": directory},
                        "research": {"searxng_url": "https://searx.example"},
                    },
                )

        self.assertTrue(result.ok)
        self.assertEqual(result.data["engine"], "searxng")
        self.assertEqual(result.data["fetched"], [target])
        self.assertEqual(
            [request.url.host for request in requests],
            ["searx.example", "example.com"],
        )

    async def test_bing_decodes_wrapped_result_urls(self):
        target = "https://en.wikipedia.org/wiki/Capital_punishment"
        href = self.wrapped_bing_href(target)
        real_client = httpx.AsyncClient

        async with real_client(transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                text=(
                    f'<li class="b_algo"><h2><a href="{href}">'
                    "Capital <strong>punishment</strong> &amp; rights</a></h2></li>"
                    '<li class="b_algo"><h2><a href="https://www.microsoft.com/">'
                    "Microsoft</a></h2></li>"
                ),
            )
        )) as client:
            urls = await research._bing(client, "capital punishment")

        self.assertEqual(urls, [(target, "Capital punishment & rights")])

    def test_relevant_keeps_matching_bing_results(self):
        query = "main arguments for and against the death penalty"
        results = [
            ("https://example.com/main-library", "Main Library"),
            ("https://example.com/death-penalty", "Death penalty arguments"),
        ]

        self.assertEqual(
            research._relevant(results, query),
            ["https://example.com/death-penalty"],
        )
        self.assertEqual(
            research._relevant([("https://example.com", "Other")], "the and"),
            ["https://example.com"],
        )

    async def test_irrelevant_bing_results_fall_through_to_wikipedia(self):
        query = "main arguments for and against the death penalty"
        wikipedia_urls = [
            "https://en.wikipedia.org/wiki/Capital_punishment",
            "https://en.wikipedia.org/wiki/Capital_punishment_in_the_United_States",
        ]
        bing_html = (
            '<h2><a href="https://example.com/main-library">'
            "Main Library</a></h2>"
            '<h2><a href="https://example.com/main-dictionary">'
            "Main dictionary</a></h2>"
        )

        def respond(request):
            if request.url.host == "html.duckduckgo.com":
                return httpx.Response(
                    202, text='<div class="anomaly-modal">Anomaly</div>',
                    request=request,
                )
            if request.url.host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if request.url.host == "en.wikipedia.org":
                if request.url.path == "/w/api.php":
                    return httpx.Response(
                        200,
                        json={"query": {"search": [
                            {"title": "Capital punishment"},
                            {"title": "Capital punishment in the United States"},
                        ]}},
                        request=request,
                    )
                return httpx.Response(
                    200,
                    text="<html><body>Capital punishment source.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt=query,
            inputs={"query": query},
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            self.mock_client_factory(respond),
            patch.object(
                research.llm, "complete", new_callable=AsyncMock,
                return_value="Findings.",
            ),
        ):
            result = await research.research_web(
                task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(result.data["engine"], "wikipedia")
        self.assertEqual(result.data["fetched"], wikipedia_urls)
        self.assertIn(
            "bing: Bing returned no relevant results", result.data["errors"])

    async def test_wikipedia_search_builds_quoted_page_urls(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={"query": {"search": [
                    {"title": "Capital punishment"},
                    {"title": "O'Connor case"},
                ]}},
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
        ) as client:
            urls = await research._wikipedia(client, "capital punishment")

        self.assertEqual(
            urls,
            [
                "https://en.wikipedia.org/wiki/Capital_punishment",
                "https://en.wikipedia.org/wiki/O%27Connor_case",
            ],
        )
        params = requests[0].url.params
        self.assertEqual(params["action"], "query")
        self.assertEqual(params["list"], "search")
        self.assertEqual(params["srsearch"], "capital punishment")
        self.assertEqual(params["format"], "json")
        self.assertEqual(params["srlimit"], "5")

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
                research, "_wikipedia", new_callable=AsyncMock,
                side_effect=RuntimeError("Wikipedia returned no results"),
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
        self.assertIn("wikipedia", result.error.casefold())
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
