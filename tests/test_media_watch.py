import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.contracts import Task
from alfred.worker.handlers import media


class MediaWatchPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def _watch(self, worker):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "film.mp4"
            video.write_bytes(b"video")
            video.with_suffix(".srt").write_text(
                "1\n00:00:00,000 --> 00:00:30,000\nA line of dialogue.\n"
            )

            async def extract_frame(_path, _stamp, output):
                Path(output).write_bytes(b"frame")
                return True

            task = Task(
                capability="media.watch",
                prompt="Watch this",
                inputs={"path": str(video), "title": "A film"},
            )
            cfg = {
                "core": {
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "api_base": "https://hosted.example/v1",
                    "ollama_url": "http://core-ollama:11434",
                    "keep_alive": "15m",
                    "num_ctx": 2048,
                    "num_predict": 512,
                },
                "worker": worker,
            }
            synthesis = {
                "title": "A film",
                "summary": "A short story.",
                "emotional_core": "Trust.",
                "take": "A thoughtful film.",
                "lessons": [],
            }
            with (
                patch.object(media.shutil, "which", return_value="/usr/bin/ffmpeg"),
                patch.object(
                    media, "_ffprobe_duration", new_callable=AsyncMock,
                    return_value=30,
                ),
                patch.object(
                    media, "_extract_watch_frame", new_callable=AsyncMock,
                    side_effect=extract_frame,
                ),
                patch.object(
                    media.llm, "complete", new_callable=AsyncMock,
                    return_value="A segment note.",
                ) as complete,
                patch.object(
                    media.llm, "complete_json", new_callable=AsyncMock,
                    return_value=synthesis,
                ) as complete_json,
            ):
                result = await media.media_watch(task, cfg)

        return result, complete.await_args_list, complete_json.await_args

    def assert_local_calls(self, result, segment_calls, synthesis_call,
                           vision_model, watch_model, ollama_url):
        self.assertTrue(result.ok)
        self.assertEqual(len(segment_calls), 1)
        self.assertEqual(len(segment_calls[0].kwargs["images"]), 3)
        all_configs = [call.args[1] for call in segment_calls]
        all_configs.append(synthesis_call.args[1])
        for local_cfg in all_configs:
            self.assertEqual(local_cfg["core"]["provider"], "ollama")
            self.assertNotEqual(local_cfg["core"]["model"], "gpt-4o-mini")
            self.assertNotIn("api_base", local_cfg["core"])
            self.assertEqual(local_cfg["core"]["model"], watch_model)
            self.assertEqual(local_cfg["core"]["ollama_url"], ollama_url)
            self.assertEqual(local_cfg["core"]["keep_alive"], "15m")
            self.assertEqual(local_cfg["core"]["num_ctx"], 2048)
            self.assertEqual(local_cfg["core"]["num_predict"], 512)
        self.assertEqual(
            [call.kwargs["model"] for call in segment_calls],
            [vision_model] * len(segment_calls),
        )

    async def test_watch_uses_local_defaults_with_hosted_core(self):
        result, segment_calls, synthesis_call = await self._watch({})
        self.assert_local_calls(
            result, segment_calls, synthesis_call,
            vision_model="llava:7b",
            watch_model="qwen2.5:7b",
            ollama_url="http://core-ollama:11434",
        )

    async def test_watch_respects_worker_local_model_overrides(self):
        result, segment_calls, synthesis_call = await self._watch({
            "vision_model": "worker-llava",
            "watch_model": "worker-watch",
            "ollama_url": "http://worker-ollama:11434",
        })
        self.assert_local_calls(
            result, segment_calls, synthesis_call,
            vision_model="worker-llava",
            watch_model="worker-watch",
            ollama_url="http://worker-ollama:11434",
        )
