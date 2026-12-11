import unittest

import httpx

from alfred.worker.handlers import research


class WikipediaUserAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_wikipedia_uses_a_robot_policy_user_agent(self):
        def respond(request):
            user_agent = request.headers.get("User-Agent", "")
            if "Mozilla" in user_agent:
                return httpx.Response(403, request=request)
            return httpx.Response(
                200,
                json={"query": {"search": [
                    {"title": "Radeon RX 5000 series"},
                ]}},
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
            headers={"User-Agent": research.USER_AGENT},
        ) as client:
            results = await research._wikipedia(client, "RX 5700 XT")

        self.assertEqual(
            results,
            [(
                "https://en.wikipedia.org/wiki/Radeon_RX_5000_series",
                "Radeon RX 5000 series",
            )],
        )


if __name__ == "__main__":
    unittest.main()
