import unittest
from unittest.mock import AsyncMock, patch

import httpx

from alfred.contracts import Task
from alfred.worker.handlers import web


class WebHandlerTests(unittest.IsolatedAsyncioTestCase):
    def test_first_video_decodes_escaped_title(self):
        sample = (
            r'{"videoRenderer":{"videoId":"abcdefghijk",'
            r'"title":{"runs":[{"text":"Rock \u0026 Roll"}]}}}'
        )

        self.assertEqual(web.first_video(sample), ("abcdefghijk", "Rock & Roll"))

    async def test_search_opens_first_validated_video(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                text=(
                    r'{"videoRenderer":{"videoId":"abcdefghijk",'
                    r'"title":{"runs":[{"text":"Rock \u0026 Roll"}]}}}'
                ),
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        opener = AsyncMock(return_value=True)
        with (
            patch.object(web, "_client", return_value=client),
            patch.object(web, "open_url", opener),
        ):
            result = await web.media_play(
                Task(capability="media.play", prompt="play music",
                     inputs={"query": "rock and roll"}),
                {},
            )

        self.assertEqual(result.status, "ok")
        self.assertEqual(
            result.summary,
            'Playing "Rock & Roll" on YouTube: '
            "https://www.youtube.com/watch?v=abcdefghijk",
        )
        self.assertEqual(
            str(requests[0].url),
            "https://www.youtube.com/results?search_query=rock+and+roll",
        )
        self.assertEqual(requests[0].headers["accept-language"], "en")
        self.assertTrue(requests[0].headers["user-agent"].startswith("Mozilla/5.0"))
        opener.assert_awaited_once_with(
            "https://www.youtube.com/watch?v=abcdefghijk")

    async def test_valid_direct_video_url_is_normalized(self):
        with (
            patch.object(web, "_client") as client_factory,
            patch.object(web, "open_url", new_callable=AsyncMock,
                         return_value=True) as opener,
        ):
            result = await web.media_play(
                Task(capability="media.play", prompt="Play this video",
                     inputs={"url": "https://youtu.be/abcdefghijk"}),
                {},
            )

        self.assertEqual(result.status, "ok")
        self.assertEqual(
            result.summary,
            'Playing "abcdefghijk" on YouTube: '
            "https://www.youtube.com/watch?v=abcdefghijk",
        )
        client_factory.assert_not_called()
        opener.assert_awaited_once_with(
            "https://www.youtube.com/watch?v=abcdefghijk")

    async def test_no_results_is_rejected(self):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=""))
        )
        with (
            patch.object(web, "_client", return_value=client),
            patch.object(web, "open_url", new_callable=AsyncMock) as opener,
        ):
            result = await web.media_play(
                Task(capability="media.play", prompt="Search YouTube",
                     inputs={"query": "lost video"}), {})

        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.error, "No YouTube results for 'lost video'.")
        opener.assert_not_awaited()

    async def test_non_youtube_url_is_rejected_without_opening(self):
        with (
            patch.object(web, "_client") as client_factory,
            patch.object(web, "open_url", new_callable=AsyncMock) as opener,
        ):
            result = await web.media_play(
                Task(capability="media.play", prompt="Play this URL",
                     inputs={"url": "https://example.com/video"}), {})

        self.assertEqual(result.status, "rejected")
        client_factory.assert_not_called()
        opener.assert_not_awaited()
