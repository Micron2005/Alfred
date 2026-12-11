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

    def test_pick_sources_selects_general_and_topic_sources(self):
        self.assertEqual(
            research._pick_sources("why is the sky blue", False),
            (
                ["bing"],
                ["wikipedia", "duckduckgo", "stackexchange", "github",
                 "arxiv", "hackernews"],
            ),
        )
        self.assertEqual(
            research._pick_sources("python asyncio gather exceptions", False),
            (
                ["bing", "stackexchange", "github"],
                ["wikipedia", "duckduckgo", "arxiv", "hackernews"],
            ),
        )
        first_round, _ = research._pick_sources(
            "quantum error correction paper", False)
        self.assertIn("arxiv", first_round)
        self.assertEqual(
            research._pick_sources("why is the sky blue", True),
            (
                ["searxng"],
                ["bing", "wikipedia", "duckduckgo", "stackexchange", "github",
                 "arxiv", "hackernews"],
            ),
        )
        first_round, fallback = research._pick_sources(
            "Hacker News startup launch hn", False)
        self.assertIn("hackernews", first_round)
        self.assertNotIn("hackernews", fallback)

    def test_pick_sources_matches_versioned_code_topics(self):
        for query in (
            "c++20 concepts example",
            "C#12 primary constructors",
            "python3.12 venv not activating",
        ):
            with self.subTest(query=query):
                first_round, _ = research._pick_sources(query, False)
                self.assertEqual(
                    first_round, ["bing", "stackexchange", "github"])

        first_round, _ = research._pick_sources("capital of france", False)
        self.assertEqual(first_round, ["bing"])

    async def test_bing_sufficient_results_skip_fallback_sources(self):
        targets = [
            "https://example.com/penalty-one",
            "https://example.com/penalty-two",
            "https://example.com/penalty-three",
        ]
        bing_html = "".join(
            f'<h2><a href="{url}">Death penalty arguments {index}</a></h2>'
            for index, url in enumerate(targets)
        )
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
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
            prompt="Find arguments for and against the death penalty.",
            inputs={"query": "death penalty arguments"},
        )
        with tempfile.TemporaryDirectory() as directory:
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
        self.assertEqual(result.data["fetched"], targets)
        self.assertEqual(
            {request.url.host for request in requests},
            {"www.bing.com", "example.com"},
        )
        complete.assert_awaited_once()

    async def test_unreadable_first_round_results_trigger_fallback(self):
        bing_urls = [
            f"https://example.com/penalty-{index}" for index in range(3)
        ]
        wiki_url = "https://en.wikipedia.org/wiki/Death_penalty_history"
        bing_html = "".join(
            f'<h2><a href="{url}">Death penalty arguments {index}</a></h2>'
            for index, url in enumerate(bing_urls)
        )
        requests = []

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if host == "example.com":
                return httpx.Response(503, request=request)
            if host == "en.wikipedia.org" and request.url.path == "/w/api.php":
                return httpx.Response(
                    200,
                    json={"query": {"search": [
                        {"title": "Death penalty history"},
                    ]}},
                    request=request,
                )
            if host == "en.wikipedia.org":
                return httpx.Response(
                    200,
                    text="<html><body>Readable Wikipedia source.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            if host == "html.duckduckgo.com":
                return httpx.Response(202, text="Anomaly", request=request)
            if host == "api.stackexchange.com":
                return httpx.Response(200, json={"items": []}, request=request)
            if host == "api.github.com":
                return httpx.Response(200, json={"items": []}, request=request)
            if host == "export.arxiv.org":
                return httpx.Response(
                    200,
                    text='<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
                    request=request,
                )
            if host == "hn.algolia.com":
                return httpx.Response(200, json={"hits": []}, request=request)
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
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(result.data["fetched"], [wiki_url])
        self.assertTrue(any(
            request.url.host == "en.wikipedia.org"
            and request.url.path == "/w/api.php"
            for request in requests
        ))

    async def test_fallback_deduplicates_equivalent_urls_and_continues(self):
        bing_shared = "https://example.com/shared/"
        bing_second = "https://example.com/bing-second"
        wiki_variant = "http://example.com/shared"
        wiki_new = "https://example.com/wiki-new"
        ddg_new = "https://example.com/ddg-new"
        bing_html = (
            f'<h2><a href="{bing_shared}">Death</a></h2>'
            f'<h2><a href="{bing_second}">'
            "Death penalty arguments</a></h2>"
        )
        requests = []

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if host == "html.duckduckgo.com":
                return httpx.Response(
                    200,
                    text=(
                        f'<a class="result__a" href="{ddg_new}">'
                        "Death penalty debate</a>"
                    ),
                    request=request,
                )
            if host == "example.com" and request.url.path == "/wiki-new":
                return httpx.Response(503, request=request)
            if host == "example.com":
                return httpx.Response(
                    200,
                    text="<html><body>Readable source.</body></html>",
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
                    research, "_wikipedia", new_callable=AsyncMock,
                    return_value=[
                        (wiki_variant, "Death penalty history"),
                        (wiki_new, "Death penalty guide"),
                    ],
                ) as wikipedia_search,
                patch.object(
                    research.llm, "complete", new_callable=AsyncMock,
                    return_value="Findings.",
                ),
            ):
                result = await research.research_web(
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(
            result.data["fetched"], [bing_second, bing_shared, ddg_new])
        fetched_keys = [
            research._url_key(url) for url in result.data["fetched"]
        ]
        self.assertEqual(len(set(fetched_keys)), len(fetched_keys))
        self.assertEqual(
            sum(
                request.url.host == "example.com"
                and request.url.path.rstrip("/") == "/shared"
                for request in requests
            ),
            1,
        )
        self.assertTrue(any(
            request.url.host == "html.duckduckgo.com" for request in requests))
        wikipedia_search.assert_awaited_once()

    async def test_wikipedia_is_next_fallback_and_stops_when_sufficient(self):
        bing_url = "https://example.com/penalty"
        wiki_urls = [
            "https://en.wikipedia.org/wiki/Death_penalty_history",
            "https://en.wikipedia.org/wiki/Death_penalty_debate",
        ]
        requests = []

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(
                    200,
                    text=(
                        f'<h2><a href="{bing_url}">'
                        "Death penalty arguments</a></h2>"
                    ),
                    request=request,
                )
            if host == "en.wikipedia.org" and request.url.path == "/w/api.php":
                return httpx.Response(
                    200,
                    json={"query": {"search": [
                        {"title": "Death penalty history"},
                        {"title": "Death penalty debate"},
                    ]}},
                    request=request,
                )
            if host in {"example.com", "en.wikipedia.org"}:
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
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(
            result.data["fetched"], [bing_url, *wiki_urls])
        self.assertEqual(result.data["engine"], "bing+wikipedia")
        self.assertEqual(requests[0].url.host, "www.bing.com")
        wiki_search_index = next(
            index for index, request in enumerate(requests)
            if request.url.host == "en.wikipedia.org"
            and request.url.path == "/w/api.php"
        )
        self.assertEqual(
            {request.url.host for request in requests[:wiki_search_index]},
            {"www.bing.com", "example.com"},
        )
        self.assertNotIn(
            "html.duckduckgo.com", {request.url.host for request in requests})
        self.assertNotIn(
            "api.stackexchange.com",
            {request.url.host for request in requests},
        )
        self.assertNotIn(
            "api.github.com", {request.url.host for request in requests})
        self.assertNotIn(
            "export.arxiv.org", {request.url.host for request in requests})
        self.assertNotIn(
            "hn.algolia.com", {request.url.host for request in requests})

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
        targets = [
            "https://example.com/article-one",
            "https://example.com/article-two",
            "https://example.com/article-three",
        ]
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host == "searx.example":
                return httpx.Response(
                    200,
                    json={"results": [
                        {
                            "url": url,
                            "title": f"Death penalty arguments {index}",
                        }
                        for index, url in enumerate(targets)
                    ]},
                    request=request,
                )
            if request.url.host == "example.com":
                return httpx.Response(
                    200,
                    text="<html><body>Source text.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            return httpx.Response(503, request=request)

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
        self.assertEqual(result.data["fetched"], targets)
        self.assertEqual(
            {request.url.host for request in requests},
            {"searx.example", "example.com"},
        )

    async def test_failed_searxng_queries_bing_before_fetching(self):
        stack_urls = [
            f"https://example.com/stack-{index}" for index in range(3)
        ]
        github_urls = [
            f"https://example.com/github-{index}" for index in range(3)
        ]
        bing_url = "https://example.com/bing-result"
        bing_html = (
            f'<h2><a href="{bing_url}">'
            "Python asyncio gather exceptions</a></h2>"
        )
        requests = []

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "searx.example":
                raise httpx.ConnectError("getaddrinfo failed", request=request)
            if host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if host == "api.stackexchange.com":
                return httpx.Response(
                    200,
                    json={"items": [
                        {
                            "link": url,
                            "title": f"Python asyncio gather exceptions {index}",
                        }
                        for index, url in enumerate(stack_urls)
                    ]},
                    request=request,
                )
            if host == "api.github.com":
                return httpx.Response(
                    200,
                    json={"items": [
                        {
                            "html_url": url,
                            "full_name": f"example/python-asyncio-{index}",
                            "description": "Python asyncio gather exceptions",
                        }
                        for index, url in enumerate(github_urls)
                    ]},
                    request=request,
                )
            if host == "example.com":
                return httpx.Response(
                    200,
                    text="<html><body>Python asyncio source.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt="Find Python asyncio gather exceptions.",
            inputs={"query": "python asyncio gather exceptions"},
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

        hosts = [request.url.host for request in requests]
        self.assertTrue(result.ok)
        self.assertIn(bing_url, result.data["fetched"])
        self.assertIn("bing", result.data["engine"].split("+"))
        self.assertTrue(any(
            error.startswith("searxng:") for error in result.data["errors"]))
        bing_search_index = hosts.index("www.bing.com")
        first_page_index = hosts.index("example.com")
        self.assertLess(bing_search_index, first_page_index)

    async def test_successful_searxng_results_skip_bing(self):
        targets = [
            f"https://example.com/sky-{index}" for index in range(3)
        ]
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host == "searx.example":
                return httpx.Response(
                    200,
                    json={"results": [
                        {
                            "url": url,
                            "title": f"Why the sky is blue {index}",
                        }
                        for index, url in enumerate(targets)
                    ]},
                    request=request,
                )
            if request.url.host == "example.com":
                return httpx.Response(
                    200,
                    text="<html><body>Sky appears blue.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt="Why is the sky blue?",
            inputs={"query": "why is the sky blue"},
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
        self.assertEqual(result.data["fetched"], targets)
        self.assertEqual(result.data["engine"], "searxng")
        self.assertNotIn(
            "www.bing.com", {request.url.host for request in requests})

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

    async def test_digit_query_terms_make_bing_results_strong(self):
        query = "radeon rx 5700 xt power draw"
        numeric_target = "https://example.com/result-numeric"
        other_targets = [
            "https://example.com/result-power",
            "https://example.com/result-draw",
            "https://example.com/result-power-draw",
        ]
        results = [
            (numeric_target, "5700 Radeon"),
            (other_targets[0], "Radeon Power"),
            (other_targets[1], "Radeon Draw"),
            (other_targets[2], "Power Draw"),
        ]
        bing_html = "".join(
            f'<h2><a href="{url}">{title}</a></h2>'
            for url, title in results
        )

        def respond(request):
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if host == "html.duckduckgo.com":
                return httpx.Response(202, text="Anomaly", request=request)
            if host == "en.wikipedia.org":
                return httpx.Response(
                    200, json={"query": {"search": []}}, request=request)
            if host == "api.stackexchange.com":
                return httpx.Response(200, json={"items": []}, request=request)
            if host == "hn.algolia.com":
                return httpx.Response(200, json={"hits": []}, request=request)
            if host == "api.github.com":
                return httpx.Response(200, json={"items": []}, request=request)
            if host == "export.arxiv.org":
                return httpx.Response(
                    200,
                    text='<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
                    request=request,
                )
            return httpx.Response(
                200,
                text="<html><body>Source text.</body></html>",
                headers={"content-type": "text/html"},
                request=request,
            )

        task = Task(
            capability="research.web",
            prompt="Find Radeon RX 5700 XT power draw.",
            inputs={"query": query},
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
                    task, {"core": {"artifact_dir": directory}})

        self.assertIn("5700", research._query_terms(query))
        self.assertTrue(result.ok)
        self.assertEqual(result.data["fetched"], [
            numeric_target, *other_targets,
        ])

    async def test_irrelevant_bing_results_are_dropped_and_wikipedia_is_scored(self):
        query = "main arguments for and against the death penalty"
        wikipedia_urls = [
            "https://en.wikipedia.org/wiki/Death_penalty",
            "https://en.wikipedia.org/wiki/Death_penalty_history",
            "https://en.wikipedia.org/wiki/Death_penalty_debate",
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
                            {"title": "Death penalty"},
                            {"title": "Death penalty history"},
                            {"title": "Death penalty debate"},
                            {"title": "Radeon 400 series"},
                        ]}},
                        request=request,
                    )
                return httpx.Response(
                    200,
                    text="<html><body>Death penalty source.</body></html>",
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
        self.assertNotIn(
            "https://en.wikipedia.org/wiki/Radeon_400_series",
            result.data["fetched"],
        )
        self.assertFalse(any("no relevant results" in error
                             for error in result.data["errors"]))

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
            results = await research._wikipedia(client, "capital punishment")

        self.assertEqual(
            results,
            [
                (
                    "https://en.wikipedia.org/wiki/Capital_punishment",
                    "Capital punishment",
                ),
                (
                    "https://en.wikipedia.org/wiki/O%27Connor_case",
                    "O'Connor case",
                ),
            ],
        )
        params = requests[0].url.params
        self.assertEqual(params["action"], "query")
        self.assertEqual(params["list"], "search")
        self.assertEqual(params["srsearch"], "capital punishment")
        self.assertEqual(params["format"], "json")
        self.assertEqual(params["srlimit"], "5")

    async def test_hackernews_parser_handles_urls_and_item_links(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={"hits": [
                    {"objectID": "1"},
                    {
                        "title": "A &amp; B",
                        "url": "https://example.com/story",
                    },
                    {
                        "story_title": "Another story",
                        "objectID": "2",
                    },
                ]},
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
        ) as client:
            results = await research._hackernews(client, "example query")

        self.assertEqual(
            results,
            [
                ("https://example.com/story", "A & B"),
                ("https://news.ycombinator.com/item?id=2", "Another story"),
            ],
        )
        self.assertEqual(
            requests[0].headers["User-Agent"], research.ALFRED_USER_AGENT)

    async def test_stackexchange_parser_returns_unescaped_url_and_title(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"items": [{
                    "link": "https://stackoverflow.com/q/1",
                    "title": "A &amp; B",
                }]},
                request=request,
            )
        )) as client:
            results = await research._stackexchange(client, "example query")

        self.assertEqual(
            results,
            [("https://stackoverflow.com/q/1", "A & B")],
        )

    async def test_github_parser_combines_repository_and_description(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"items": [{
                    "html_url": "https://github.com/example/project",
                    "full_name": "example/project",
                    "description": "A &amp; B",
                }]},
                request=request,
            )
        )) as client:
            results = await research._github(client, "example query")

        self.assertEqual(
            results,
            [("https://github.com/example/project", "example/project A & B")],
        )

    async def test_arxiv_parser_normalizes_atom_entries(self):
        feed = """
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>http://arxiv.org/abs/1234.5678</id>
            <title>
              A &amp; B
              research paper
            </title>
          </entry>
        </feed>
        """
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=feed, request=request)
        )) as client:
            results = await research._arxiv(client, "example query")

        self.assertEqual(
            results,
            [("https://arxiv.org/abs/1234.5678", "A & B research paper")],
        )

    async def test_merge_interleaves_deduplicates_and_caps_source_results(self):
        target = "https://example.com/shared/"
        bing_urls = [
            target,
            "https://example.com/bing-2",
            "https://example.com/bing-3",
            "https://example.com/bing-4",
            "https://example.com/bing-5",
        ]
        stack_urls = [
            "http://example.com/shared",
            "https://example.com/stack-2",
            "https://example.com/stack-3",
            "https://example.com/stack-4",
            "https://example.com/stack-5",
        ]
        github_urls = [
            f"https://github.com/example/repo-{index}" for index in range(5)
        ]
        arxiv_urls = [
            f"https://arxiv.org/abs/1234.{index:04d}" for index in range(5)
        ]
        hn_urls = [
            f"https://news.ycombinator.com/item?id={index}" for index in range(5)
        ]
        title = "Python research paper startup result"
        bing_html = "".join(
            f'<h2><a href="{url}">{title} {index}</a></h2>'
            for index, url in enumerate(bing_urls)
        )
        requests = []
        atom_feed = (
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            + "".join(
                f"<entry><id>http://arxiv.org/abs/1234.{index:04d}</id>"
                f"<title>{title} arxiv {index}</title></entry>"
                for index in range(5)
            )
            + "</feed>"
        )

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if host == "api.stackexchange.com":
                return httpx.Response(
                    200,
                    json={"items": [
                        {"link": url, "title": f"{title} stack {index}"}
                        for index, url in enumerate(stack_urls)
                    ]},
                    request=request,
                )
            if host == "api.github.com":
                return httpx.Response(
                    200,
                    json={"items": [
                        {
                            "html_url": url,
                            "full_name": f"example/repo-{index}",
                            "description": f"{title} github",
                        }
                        for index, url in enumerate(github_urls)
                    ]},
                    request=request,
                )
            if host == "export.arxiv.org":
                return httpx.Response(
                    200,
                    text=atom_feed,
                    request=request,
                )
            if host == "hn.algolia.com":
                return httpx.Response(
                    200,
                    json={"hits": [
                        {
                            "url": url,
                            "title": f"{title} hacker news {index}",
                            "objectID": str(index),
                        }
                        for index, url in enumerate(hn_urls)
                    ]},
                    request=request,
                )
            return httpx.Response(
                200,
                text="<html><body>Source text.</body></html>",
                headers={"content-type": "text/html"},
                request=request,
            )

        task = Task(
            capability="research.web",
            prompt="Find a Python research paper startup.",
            inputs={"query": "python research paper startup"},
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
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(result.data["fetched"], [
            bing_urls[0],
            github_urls[0],
            arxiv_urls[0],
            hn_urls[0],
            bing_urls[1],
            stack_urls[1],
            github_urls[1],
            arxiv_urls[1],
        ])
        self.assertEqual(len(result.data["fetched"]), 8)
        self.assertEqual(
            result.data["engine"],
            "bing+stackexchange+github+arxiv+hackernews",
        )
        self.assertEqual(
            sum(request.url.path.rstrip("/") == "/shared"
                for request in requests),
            1,
        )

    async def test_weak_bing_results_top_up_a_sparse_search(self):
        targets = [
            "https://example.com/result-one",
            "https://example.com/result-two",
            "https://example.com/result-three",
        ]
        titles = ["Radeon overview", "Power measurements", "Draw figures"]
        bing_html = "".join(
            f'<h2><a href="{url}">{title}</a></h2>'
            for url, title in zip(targets, titles)
        )

        def respond(request):
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(200, text=bing_html, request=request)
            if host == "html.duckduckgo.com":
                return httpx.Response(202, text="Anomaly", request=request)
            if host == "en.wikipedia.org":
                return httpx.Response(
                    200, json={"query": {"search": []}}, request=request)
            if host == "api.stackexchange.com":
                return httpx.Response(200, json={"items": []}, request=request)
            if host == "hn.algolia.com":
                return httpx.Response(200, json={"hits": []}, request=request)
            if host == "api.github.com":
                return httpx.Response(200, json={"items": []}, request=request)
            if host == "export.arxiv.org":
                return httpx.Response(
                    200,
                    text='<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
                    request=request,
                )
            return httpx.Response(
                200,
                text="<html><body>Source text.</body></html>",
                headers={"content-type": "text/html"},
                request=request,
            )

        task = Task(
            capability="research.web",
            prompt="Find Radeon RX 5700 XT power draw.",
            inputs={"query": "radeon rx 5700 xt power draw"},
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
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(result.data["fetched"], targets)
        self.assertEqual(result.data["engine"], "bing")

    async def test_first_round_failure_is_recorded_when_fallback_succeeds(self):
        bing_url = "https://example.com/python-bing"
        github_url = "https://example.com/python-github"
        wiki_url = "https://en.wikipedia.org/wiki/Python_asyncio_gather"
        requests = []

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(
                    200,
                    text=(
                        f'<h2><a href="{bing_url}">'
                        "Python asyncio gather example</a></h2>"
                    ),
                    request=request,
                )
            if host == "api.stackexchange.com":
                return httpx.Response(503, request=request)
            if host == "api.github.com":
                return httpx.Response(
                    200,
                    json={"items": [{
                        "html_url": github_url,
                        "full_name": "example/python",
                        "description": "Python asyncio gather example",
                    }]},
                    request=request,
                )
            if host == "en.wikipedia.org" and request.url.path == "/w/api.php":
                return httpx.Response(
                    200,
                    json={"query": {"search": [
                        {"title": "Python asyncio gather"},
                    ]}},
                    request=request,
                )
            if host in {"example.com", "en.wikipedia.org"}:
                return httpx.Response(
                    200,
                    text="<html><body>Python asyncio source.</body></html>",
                    headers={"content-type": "text/html"},
                    request=request,
                )
            return httpx.Response(
                200,
                text="<html><body>Source text.</body></html>",
                headers={"content-type": "text/html"},
                request=request,
            )

        task = Task(
            capability="research.web",
            prompt="Find a Python asyncio gather example.",
            inputs={"query": "python asyncio gather exceptions"},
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
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(
            result.data["fetched"], [bing_url, github_url, wiki_url])
        self.assertEqual(result.data["engine"], "bing+github+wikipedia")
        self.assertEqual(len(result.data["errors"]), 1)
        self.assertTrue(result.data["errors"][0].startswith("stackexchange:"))
        wiki_search_index = next(
            index for index, request in enumerate(requests)
            if request.url.host == "en.wikipedia.org"
            and request.url.path == "/w/api.php"
        )
        self.assertEqual(
            {request.url.host for request in requests[:wiki_search_index]},
            {
                "www.bing.com", "api.stackexchange.com", "api.github.com",
                "example.com",
            },
        )
        self.assertNotIn(
            "html.duckduckgo.com", {request.url.host for request in requests})
        self.assertNotIn(
            "export.arxiv.org", {request.url.host for request in requests})
        self.assertNotIn(
            "hn.algolia.com", {request.url.host for request in requests})

    async def test_page_fetch_uses_alfred_agent_for_wikipedia_only(self):
        requests = []

        def respond(request):
            requests.append(request)
            if (
                request.url.host == "en.wikipedia.org"
                and "Mozilla" in request.headers.get("User-Agent", "")
            ):
                return httpx.Response(403, request=request)
            return httpx.Response(
                200,
                text="<html><body>Page <b>text</b>.</body></html>",
                headers={"content-type": "text/html"},
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
            headers={"User-Agent": research.USER_AGENT},
        ) as client:
            wikipedia_text = await research._fetch_page(
                client, "https://en.wikipedia.org/wiki/Example")
            other_text = await research._fetch_page(
                client, "https://example.com/page")

        self.assertIn("Page", wikipedia_text)
        self.assertIn("text", wikipedia_text)
        self.assertIn("Page", other_text)
        self.assertEqual(
            requests[0].headers["User-Agent"], research.ALFRED_USER_AGENT)
        self.assertEqual(
            requests[1].headers["User-Agent"], research.USER_AGENT)

    async def test_stackoverflow_fetch_uses_question_and_answer_apis(self):
        source_url = "https://stackoverflow.com/questions/12345/example"
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host == "stackoverflow.com":
                raise AssertionError("Stack Overflow page should not be fetched")
            if request.url.host != "api.stackexchange.com":
                raise AssertionError(f"unexpected request to {request.url}")
            if request.url.path.endswith("/answers"):
                return httpx.Response(
                    200,
                    json={"items": [
                        {
                            "score": 42,
                            "body": "<p>Accepted <b>answer</b> body.</p>",
                        },
                        {
                            "score": 12,
                            "body": "<p>Another answer body.</p>",
                        },
                    ]},
                    request=request,
                )
            return httpx.Response(
                200,
                json={"items": [{
                    "title": "How &amp; why?",
                    "body": "<p>Question <b>body</b> text.</p>",
                }]},
                request=request,
            )

        task = Task(
            capability="research.web",
            prompt="Summarize this question.",
            inputs={"urls": [source_url]},
        )
        with tempfile.TemporaryDirectory() as directory:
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
        self.assertEqual(result.data["fetched"], [source_url])
        self.assertEqual(
            [request.url.path for request in requests],
            [
                "/2.3/questions/12345",
                "/2.3/questions/12345/answers",
            ],
        )
        self.assertTrue(all(
            request.headers["User-Agent"] == research.ALFRED_USER_AGENT
            for request in requests
        ))
        self.assertEqual(requests[0].url.params["filter"], "withbody")
        self.assertEqual(requests[1].url.params["sort"], "votes")
        self.assertEqual(requests[1].url.params["pagesize"], "3")
        prompt = complete.await_args.args[0]
        self.assertIn("Question: How & why?", prompt)
        self.assertIn("Question", prompt)
        self.assertIn("body", prompt)
        self.assertIn("Answer (score 42)", prompt)
        self.assertIn("Accepted", prompt)
        self.assertIn("Another answer body", prompt)

    async def test_stackoverflow_permalink_fetches_missing_linked_answer_first(self):
        source_url = (
            "https://stackoverflow.com/questions/12345/example/456#456")
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host != "api.stackexchange.com":
                raise AssertionError(f"unexpected request to {request.url}")
            if request.url.path == "/2.3/questions/12345":
                return httpx.Response(
                    200,
                    json={"items": [{
                        "title": "Question title",
                        "body": "<p>Question body.</p>",
                    }]},
                    request=request,
                )
            if request.url.path == "/2.3/questions/12345/answers":
                return httpx.Response(
                    200,
                    json={"items": [
                        {
                            "answer_id": 1,
                            "score": 30,
                            "body": "<p>Top answer one.</p>",
                        },
                        {
                            "answer_id": 2,
                            "score": 20,
                            "body": "<p>Top answer two.</p>",
                        },
                        {
                            "answer_id": 3,
                            "score": 10,
                            "body": "<p>Top answer three.</p>",
                        },
                    ]},
                    request=request,
                )
            if request.url.path == "/2.3/answers/456":
                return httpx.Response(
                    200,
                    json={"items": [{
                        "answer_id": 456,
                        "score": 4,
                        "body": "<p>Linked answer body.</p>",
                    }]},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt="Summarize this Stack Overflow answer.",
            inputs={"urls": [source_url]},
        )
        with tempfile.TemporaryDirectory() as directory:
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
        self.assertEqual(result.data["fetched"], [source_url])
        self.assertEqual(
            [request.url.path for request in requests],
            [
                "/2.3/questions/12345",
                "/2.3/questions/12345/answers",
                "/2.3/answers/456",
            ],
        )
        self.assertEqual(
            requests[-1].url.params["filter"], "withbody")
        prompt = complete.await_args.args[0]
        self.assertLess(
            prompt.index("Linked answer (score 4)"),
            prompt.index("Answer (score 30)"),
        )
        self.assertLess(
            prompt.index("Linked answer body"),
            prompt.index("Top answer one"),
        )

    async def test_stackoverflow_permalink_does_not_duplicate_a_top_answer(self):
        source_url = (
            "https://stackoverflow.com/questions/12345/example/2#2")
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host != "api.stackexchange.com":
                raise AssertionError(f"unexpected request to {request.url}")
            if request.url.path == "/2.3/questions/12345":
                return httpx.Response(
                    200,
                    json={"items": [{
                        "title": "Question title",
                        "body": "<p>Question body.</p>",
                    }]},
                    request=request,
                )
            if request.url.path == "/2.3/questions/12345/answers":
                return httpx.Response(
                    200,
                    json={"items": [
                        {
                            "answer_id": 1,
                            "score": 30,
                            "body": "<p>Top answer one.</p>",
                        },
                        {
                            "answer_id": 2,
                            "score": 20,
                            "body": "<p>Linked top answer body.</p>",
                        },
                        {
                            "answer_id": 3,
                            "score": 10,
                            "body": "<p>Top answer three.</p>",
                        },
                    ]},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt="Summarize this Stack Overflow answer.",
            inputs={"urls": [source_url]},
        )
        with tempfile.TemporaryDirectory() as directory:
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
        self.assertEqual(result.data["fetched"], [source_url])
        self.assertEqual(
            [request.url.path for request in requests],
            [
                "/2.3/questions/12345",
                "/2.3/questions/12345/answers",
            ],
        )
        prompt = complete.await_args.args[0]
        self.assertEqual(prompt.count("Linked top answer body"), 1)
        self.assertEqual(prompt.count("Answer (score 20)"), 1)

    async def test_long_stackoverflow_question_keeps_linked_answer_in_excerpt(self):
        source_url = (
            "https://stackoverflow.com/questions/12345/example/456#456")
        question_body = "q" * (research.PAGE_CHARS + 1000)
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.host != "api.stackexchange.com":
                raise AssertionError(f"unexpected request to {request.url}")
            if request.url.path == "/2.3/questions/12345":
                return httpx.Response(
                    200,
                    json={"items": [{
                        "title": "Long question",
                        "body": f"<p>{question_body}</p>",
                    }]},
                    request=request,
                )
            if request.url.path == "/2.3/questions/12345/answers":
                return httpx.Response(
                    200,
                    json={"items": []},
                    request=request,
                )
            if request.url.path == "/2.3/answers/456":
                return httpx.Response(
                    200,
                    json={"items": [{
                        "answer_id": 456,
                        "score": 5,
                        "body": "<p>Linked answer body marker.</p>",
                    }]},
                    request=request,
                )
            raise AssertionError(f"unexpected request to {request.url}")

        task = Task(
            capability="research.web",
            prompt="Summarize this Stack Overflow answer.",
            inputs={"urls": [source_url]},
        )
        with tempfile.TemporaryDirectory() as directory:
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
        self.assertEqual(result.data["fetched"], [source_url])
        prompt = complete.await_args.args[0]
        source_header = f"[{source_url}]\n"
        page_start = prompt.index(source_header) + len(source_header)
        page_excerpt = prompt[page_start:page_start + research.PAGE_CHARS]
        self.assertIn("Linked answer body marker.", page_excerpt)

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
                research, "_stackexchange", new_callable=AsyncMock,
                side_effect=RuntimeError("Stack Exchange returned no results"),
            ),
            patch.object(
                research, "_hackernews", new_callable=AsyncMock,
                side_effect=RuntimeError("Hacker News returned no results"),
            ),
            patch.object(
                research, "_github", new_callable=AsyncMock,
                side_effect=RuntimeError("GitHub returned no results"),
            ),
            patch.object(
                research, "_arxiv", new_callable=AsyncMock,
                side_effect=RuntimeError("arXiv returned no results"),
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
        self.assertIn("stackexchange", result.error.casefold())
        self.assertIn("hackernews", result.error.casefold())
        self.assertIn("github", result.error.casefold())
        self.assertIn("arxiv", result.error.casefold())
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

    async def test_malformed_url_is_a_fetch_error_and_later_urls_continue(self):
        bad_url = "http://[bad/page"
        good_url = "https://example.com/ok"
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                text="<html><body>Readable page.</body></html>",
                headers={"content-type": "text/html"},
                request=request,
            )

        task = Task(
            capability="research.web",
            prompt="Summarize these pages.",
            inputs={"urls": [bad_url, good_url]},
        )
        with tempfile.TemporaryDirectory() as directory:
            with (
                self.mock_client_factory(respond),
                patch.object(
                    research.llm, "complete", new_callable=AsyncMock,
                    return_value="Summary.",
                ) as complete,
            ):
                result = await research.research_web(
                    task, {"core": {"artifact_dir": directory}})

        self.assertTrue(result.ok)
        self.assertEqual(result.data["fetched"], [good_url])
        self.assertEqual(
            [request.url.host for request in requests], ["example.com"])
        prompt = complete.await_args.args[0]
        self.assertIn(f"[{bad_url}] fetch failed:", prompt)
