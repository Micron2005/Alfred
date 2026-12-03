import asyncio
import base64
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

import alfred.core.sight as sight_module
from alfred.core.sight import Sight


class MemoryState:
    def __init__(self):
        self.values = {}

    def setting(self, key, default=""):
        return self.values.get(key, default)

    def set_setting(self, key, value):
        self.values[key] = value


class LiveSightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.to_png = Mock(return_value=b"encoded-frame")
        self.mss_patch = patch.object(
            sight_module,
            "mss",
            SimpleNamespace(tools=SimpleNamespace(to_png=self.to_png)),
        )
        self.mss_patch.start()
        self.addCleanup(self.mss_patch.stop)

    def make_sight(self, busy=None):
        sight = Sight(
            {
                "sight": {
                    "enabled": True,
                    "glance_s": 7,
                    "frame_s": 0.1,
                    "change_threshold": 0.02,
                    "refresh_s": 120,
                },
                "core": {"vision_model": "test-vision"},
            },
            MemoryState(),
            busy or (lambda: False),
        )
        sight.live = True
        sight.available = True
        sight.reason = ""
        sight._checked_at = time.time()
        return sight

    async def wait_for_description(self, sight):
        task = sight._description_task
        self.assertIsNotNone(task)
        await task

    async def test_unchanged_screen_does_not_describe_or_encode_across_ticks(self):
        sight = self.make_sight()
        thumb = np.zeros((3, 4), dtype=np.uint8)
        sight._described_thumb = thumb.copy()
        sight._described_at = time.monotonic()
        sight._grab = AsyncMock(return_value=((b"same-rgb", (4, 3)), thumb))

        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock) as complete:
            for _ in range(5):
                await sight._live_tick()
            complete.assert_not_awaited()
            self.to_png.assert_not_called()

    async def test_changed_screen_is_described_once_while_call_is_in_flight(self):
        sight = self.make_sight()
        sight._described_thumb = np.zeros((3, 4), dtype=np.uint8)
        sight._described_at = time.monotonic()
        changed = np.full((3, 4), 32, dtype=np.uint8)
        sight._grab = AsyncMock(return_value=((b"changed-rgb", (4, 3)), changed))
        started = asyncio.Event()
        release = asyncio.Event()

        async def wait_for_release(*_args, **_kwargs):
            started.set()
            await release.wait()
            return "a changed screen"

        with patch("alfred.core.sight.llm.complete", new=AsyncMock(
                side_effect=wait_for_release)) as complete:
            await sight._live_tick()
            await asyncio.wait_for(started.wait(), timeout=1)
            await sight._live_tick()
            await sight._live_tick()
            self.assertEqual(complete.await_count, 1)
            self.to_png.assert_called_once_with(b"changed-rgb", (4, 3))
            release.set()
            await self.wait_for_description(sight)
            await sight._live_tick()
            self.assertEqual(complete.await_count, 1)

    async def test_refresh_forces_description_when_thumbnail_is_unchanged(self):
        sight = self.make_sight()
        thumb = np.zeros((3, 4), dtype=np.uint8)
        sight._described_thumb = thumb.copy()
        sight._described_at = time.monotonic() - sight.refresh_s - 1
        sight._grab = AsyncMock(return_value=((b"same-rgb", (4, 3)), thumb))

        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock,
                   return_value="refreshed") as complete:
            await sight._live_tick()
            await self.wait_for_description(sight)
            complete.assert_awaited_once()

    async def test_busy_defers_description_until_next_tick(self):
        state = {"busy": True}
        sight = self.make_sight(lambda: state["busy"])
        sight._described_thumb = np.zeros((3, 4), dtype=np.uint8)
        sight._described_at = time.monotonic()
        changed = np.full((3, 4), 64, dtype=np.uint8)
        sight._grab = AsyncMock(return_value=((b"changed-rgb", (4, 3)), changed))

        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock,
                   return_value="changed") as complete:
            await sight._live_tick()
            complete.assert_not_awaited()
            state["busy"] = False
            await sight._live_tick()
            await self.wait_for_description(sight)
            complete.assert_awaited_once()

    async def test_glance_reuses_a_fresh_live_frame(self):
        sight = self.make_sight()
        sight._frame = (b"fresh-rgb", (4, 3))
        sight._frame_at = time.monotonic()
        sight._grab = AsyncMock()

        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock,
                   return_value="the answer") as complete:
            answer = await sight.glance("What is open?")

        self.assertEqual(answer, "the answer")
        sight._grab.assert_not_awaited()
        self.assertEqual(
            base64.b64decode(complete.await_args.kwargs["images"][0]),
            b"encoded-frame",
        )
        self.to_png.assert_called_once_with(b"fresh-rgb", (4, 3))

    async def test_look_away_clears_frames_and_stops_grabbing(self):
        sight = self.make_sight()
        sight._frame = (b"rgb-frame", (2, 2))
        sight._frame_at = time.monotonic()
        sight._thumb = np.ones((2, 2), dtype=np.uint8)
        sight._described_thumb = sight._thumb.copy()
        sight.glances.append({"at": time.time(), "text": "note"})
        sight.last = sight.glances[-1]
        sight._grab = AsyncMock()

        sight.set_open(False)
        await sight._live_tick()

        self.assertIsNone(sight._frame)
        self.assertIsNone(sight._frame_at)
        self.assertIsNone(sight._thumb)
        self.assertIsNone(sight._described_thumb)
        self.assertFalse(sight.glances)
        self.assertIsNone(sight.last)
        sight._grab.assert_not_awaited()

    async def test_missing_mss_uses_capture_and_fallback_glance_cadence(self):
        with patch.object(sight_module, "mss", None):
            sight = Sight(
                {"sight": {"enabled": True, "glance_s": 7}},
                MemoryState(), lambda: False,
            )
        self.assertFalse(sight.live)

        async def fake_capture(path):
            path.write_bytes(b"fallback-frame")
            return True, ""

        with patch("alfred.core.sight.capture", new=AsyncMock(
                side_effect=fake_capture)) as capture:
            frame, thumb = await sight._grab()
        self.assertEqual(frame, b"fallback-frame")
        self.assertIsNone(thumb)
        capture.assert_awaited_once()
        self.assertEqual(await sight._png(frame), b"fallback-frame")
        self.to_png.assert_not_called()

        sleeps = []

        async def stop_after_sleep(delay):
            sleeps.append(delay)
            raise asyncio.CancelledError

        with (
            patch.object(sight, "check", new=AsyncMock(return_value=True)),
            patch.object(sight, "glance", new=AsyncMock(return_value="note")),
            patch.object(sight_module.asyncio, "sleep", new=stop_after_sleep),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await sight.run()
        self.assertEqual(sleeps, [7])

    async def test_thumbnail_change_triggers_description_for_same_raw_frame(self):
        sight = self.make_sight()
        sight._described_thumb = np.zeros((3, 4), dtype=np.uint8)
        sight._described_at = time.monotonic()
        sight._grab = AsyncMock(return_value=(
            (b"identical-rgb-bytes", (4, 3)),
            np.full((3, 4), 16, dtype=np.uint8),
        ))

        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock,
                   return_value="change note") as complete:
            await sight._live_tick()
            await self.wait_for_description(sight)

        self.assertEqual(
            base64.b64decode(complete.await_args.kwargs["images"][0]),
            b"encoded-frame",
        )
        complete.assert_awaited_once()

    async def test_description_encodes_a_raw_frame_once(self):
        sight = self.make_sight()
        thumb = np.full((3, 4), 32, dtype=np.uint8)
        sight._grab = AsyncMock(return_value=((b"raw-rgb", (40, 30)), thumb))

        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock,
                   return_value="a change") as complete:
            await sight._live_tick()
            await self.wait_for_description(sight)

        self.to_png.assert_called_once_with(b"raw-rgb", (40, 30))
        self.assertEqual(
            base64.b64decode(complete.await_args.kwargs["images"][0]),
            b"encoded-frame",
        )

    async def test_mss_grab_keeps_raw_frame_and_small_grayscale_thumbnail(self):
        sight = self.make_sight()

        class RawFrame:
            rgb = b"rgb-frame"
            size = (32, 32)

            def __array__(self, dtype=None, copy=None):
                pixels = np.full((32, 32, 4), 127, dtype=np.uint8)
                return pixels.astype(dtype) if dtype is not None else pixels

        raw = RawFrame()
        capture = Mock()
        capture.monitors = [{"left": 0, "top": 0, "width": 32, "height": 32}]
        capture.grab.return_value = raw
        capture.close = Mock()
        to_png = Mock(return_value=b"png-frame")
        fake_mss = SimpleNamespace(
            MSS=Mock(return_value=capture),
            tools=SimpleNamespace(to_png=to_png),
        )
        sight.live = True

        with (
            patch.object(sight_module, "mss", fake_mss),
            patch("alfred.core.sight.capture", new_callable=AsyncMock) as fallback,
        ):
            frame, thumb = await sight._grab()
            self.assertEqual(await sight._png(frame), b"png-frame")

        self.assertEqual(frame, (raw.rgb, raw.size))
        self.assertEqual(thumb.shape, (2, 2))
        self.assertTrue(np.all(np.abs(thumb.astype(int) - 127) <= 1))
        to_png.assert_called_once_with(raw.rgb, raw.size)
        capture.grab.assert_called_once_with(capture.monitors[0])
        capture.close.assert_called_once()
        fallback.assert_not_awaited()

        legacy_capture = Mock()
        legacy_capture.monitors = capture.monitors
        legacy_capture.grab.return_value = raw
        legacy_capture.close = Mock()
        to_png.reset_mock()
        legacy = SimpleNamespace(
            mss=Mock(return_value=legacy_capture),
            tools=SimpleNamespace(to_png=to_png),
        )
        with patch.object(sight_module, "mss", legacy):
            old_frame, old_thumb = await sight._grab()
        self.assertEqual(old_frame, (raw.rgb, raw.size))
        self.assertEqual(old_thumb.shape, (2, 2))
        to_png.assert_not_called()
        legacy_capture.close.assert_called_once()

    async def test_live_briefing_and_status_report_frame_age(self):
        sight = self.make_sight()
        sight._frame_at = time.monotonic() - 3
        sight.glances.append({
            "at": time.time() - 4,
            "text": "The owner is editing a note.",
            "question": None,
        })

        status = sight.status()
        briefing = sight.briefing()

        self.assertTrue(status["live"])
        self.assertEqual(status["frame_s"], 0.1)
        self.assertEqual(status["frame_ago_s"], 3)
        self.assertIn("watching the screen live", briefing)
        self.assertIn("notes below are what changed", briefing)
        self.assertIn("last frame is from 3s ago", briefing)
        self.assertIn("Frames never leave this machine", briefing)
        self.assertIn("no permission to act", briefing)


if __name__ == "__main__":
    unittest.main()
