"""Small web actions Alfred can perform on the machine running this handler."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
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
MEDIA_CONTROLS_SCRIPT = r"""
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$await = [System.Runtime.WindowsRuntimeSystemExtensions]::GetMethods() | ? { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select -First 1
function Await($op, $t) { $task = $await.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }
$mgrT = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType=WindowsRuntime]
$propsT = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties, Windows.Media.Control, ContentType=WindowsRuntime]
$mgr = Await ($mgrT::RequestAsync()) $mgrT
foreach ($s in $mgr.GetSessions()) { $p = Await ($s.TryGetMediaPropertiesAsync()) $propsT; "{0}`t{1}" -f $s.GetPlaybackInfo().PlaybackStatus, $p.Title }
"""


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


def _playback_title(title: str) -> str:
    return re.sub(r"\s*-\s*YouTube\s*$", "", title, flags=re.IGNORECASE).strip().casefold()


def _parse_playback_state(output: str, title: str) -> str:
    wanted = _playback_title(title)
    paused = False
    for line in output.splitlines():
        status, separator, session_title = line.partition("\t")
        if not separator:
            continue
        session = _playback_title(session_title)
        if not session or not wanted:
            continue
        if wanted[:25] != session[:25] and wanted not in session and session not in wanted:
            continue
        status = status.strip().casefold()
        if status == "playing":
            return "playing"
        if status == "paused":
            paused = True
    return "paused" if paused else "unknown"


async def _media_session_state(title: str, timeout: float) -> str | None:
    is_windows = sys.platform == "win32"
    try:
        is_windows = is_windows or wsl.is_wsl()
    except Exception:
        pass
    if is_windows:
        try:
            code, output = await wsl.powershell(
                MEDIA_CONTROLS_SCRIPT, timeout=timeout)
        except Exception:
            return None
        return _parse_playback_state(output, title) if code == 0 else None
    if sys.platform.startswith("linux"):
        if not shutil.which("playerctl"):
            return None
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "playerctl", "-a", "metadata", "--format",
                r"{{status}}\t{{title}}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            output, _ = await asyncio.wait_for(
                proc.communicate(), timeout=timeout)
        except (OSError, asyncio.TimeoutError):
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            return None
        if proc.returncode:
            return None
        return _parse_playback_state(output.decode(errors="replace"), title)
    return None


async def _playback_state(title: str) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 8
    last_state = "unknown"
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return last_state
        state = await _media_session_state(title, remaining)
        if state is None:
            return "unknown"
        if state == "playing":
            return state
        if state == "paused":
            last_state = state
        remaining = deadline - loop.time()
        if remaining <= 0:
            return last_state
        await asyncio.sleep(min(1, remaining))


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
    playback = await _playback_state(title)
    if playback == "playing":
        summary = (
            f'Playing "{title}" on YouTube on this computer '
            f"(confirmed by the system media controls): {url}"
        )
    elif playback == "paused":
        summary = (
            f'Opened "{title}" on YouTube on this computer, '
            f"but it is paused: {url}"
        )
    else:
        playback = "unknown"
        summary = (
            f'Opened "{title}" on YouTube on this computer. '
            f"I can't confirm it's playing: {url}"
        )
    return ok(task, summary, data={"playback": playback})
