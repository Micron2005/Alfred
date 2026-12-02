"""Small web actions Alfred can perform on the machine running this handler."""

from __future__ import annotations

import asyncio
import json
import re
import webbrowser

import httpx

from alfred import wsl
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok, refuse

YOUTUBE_RESULTS = "https://www.youtube.com/results"
YOUTUBE_WATCH = "https://www.youtube.com/watch?v="
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
YOUTUBE_URLS = (
    re.compile(r"https://(?:www\.)?youtube\.com/watch\?v=([A-Za-z0-9_-]{11})"),
    re.compile(r"https://youtu\.be/([A-Za-z0-9_-]{11})"),
)


async def open_url(url: str) -> bool:
    """Open a URL in this machine's browser."""
    try:
        if wsl.is_wsl():
            quoted_url = url.replace("'", "''")
            code, _ = await wsl.powershell(f"Start-Process '{quoted_url}'")
            return code == 0
        return bool(await asyncio.to_thread(webbrowser.open, url))
    except Exception:
        return False


def first_video(html: str) -> tuple[str, str] | None:
    """Extract the first video renderer's id and first title text after it."""
    renderer = re.search(
        r'"videoRenderer"\s*:\s*\{\s*"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"',
        html,
        re.DOTALL,
    )
    if not renderer:
        return None
    title = re.search(
        r'"title"\s*:\s*\{\s*"runs"\s*:\s*\[\s*\{\s*"text"\s*:\s*'
        r'"((?:\\.|[^"\\])*)"',
        html[renderer.end():],
        re.DOTALL,
    )
    if not title:
        return None
    try:
        text = json.loads('"' + title.group(1) + '"')
    except json.JSONDecodeError:
        return None
    return renderer.group(1), text


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient()


def _video_id(url: str) -> str | None:
    return next((match.group(1) for pattern in YOUTUBE_URLS
                 if (match := pattern.fullmatch(url))), None)


@handler("media.play")
async def media_play(task: Task, _cfg: dict) -> TaskResult:
    direct_url = task.inputs.get("url")
    if direct_url is not None:
        if not isinstance(direct_url, str) or not (video_id := _video_id(direct_url)):
            return refuse(task, "Only direct YouTube video URLs are supported.")
        title = video_id
        url = YOUTUBE_WATCH + video_id
    else:
        query = task.inputs.get("query")
        if not isinstance(query, str) or not query.strip():
            return refuse(task, "Provide a YouTube search query or video URL.")
        query = query.strip()
        try:
            async with _client() as client:
                response = await client.get(
                    YOUTUBE_RESULTS,
                    params={"search_query": query},
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept-Language": "en",
                    },
                    timeout=15,
                )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            return fail(task, f"YouTube search failed with HTTP {exc.response.status_code}.")
        except httpx.HTTPError:
            return fail(task, "YouTube search request failed.")

        video = first_video(response.text)
        if video is None:
            return refuse(task, f"No YouTube results for {query!r}.")
        video_id, title = video
        url = YOUTUBE_WATCH + video_id

    if not await open_url(url):
        return fail(task, "Could not open the video in this machine's browser.")
    return ok(task, f'Playing "{title}" on YouTube: {url}')
