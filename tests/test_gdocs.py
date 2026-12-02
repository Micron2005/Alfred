import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote, urlparse

import httpx

from alfred.capabilities import MANIFEST
from alfred.contracts import Task
from alfred.core.planner import INPUT_HINTS
from alfred.worker.handlers import registered_capabilities

try:
    from alfred.worker.handlers import gdocs
except ImportError:
    gdocs = None


@unittest.skipIf(gdocs is None, "Google OAuth libraries are not installed")
class GoogleDocsHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.registry = self.root / "google_docs.json"
        self.registry_patch = patch.object(gdocs, "REGISTRY", self.registry)
        self.registry_patch.start()
        self.addCleanup(self.registry_patch.stop)
        self.credentials_patch = patch.object(
            gdocs.google_auth, "credentials",
            return_value=type("Credentials", (), {"token": "private-token"})(),
        )
        self.credentials_patch.start()
        self.addCleanup(self.credentials_patch.stop)
        self.complete = patch.object(
            gdocs.llm, "complete", new_callable=AsyncMock,
            return_value="The requested text.",
        )
        self.complete_mock = self.complete.start()
        self.addCleanup(self.complete.stop)
        self.open_url = patch.object(
            gdocs, "open_url", new_callable=AsyncMock, return_value=True,
        )
        self.open_url_mock = self.open_url.start()
        self.addCleanup(self.open_url.stop)
        self.artifacts = self.root / "artifacts"
        self.cfg = {"core": {"artifact_dir": str(self.artifacts)}}

    def _transport_client(self, requests):
        def respond(request):
            requests.append(request)
            if request.method == "POST" and request.url.path.endswith("/documents"):
                return httpx.Response(200, json={"documentId": "doc-1"})
            if request.method == "GET":
                return httpx.Response(200, json={
                    "revisionId": "r1",
                    "body": {"content": [
                        {
                            "paragraph": {"elements": [
                                {"textRun": {"content": "The requested text.\n"}}
                            ]},
                            "endIndex": 28,
                        }
                    ]}
                })
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(respond)
        return lambda: httpx.AsyncClient(transport=transport)

    async def test_new_title_creates_doc_inserts_and_saves_registry(self):
        requests = []
        client_factory = self._transport_client(requests)
        with patch.object(gdocs, "_client", side_effect=client_factory):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Write scene one", inputs={
                    "title": "Spider-Man script", "instruction": "Write scene one",
                }),
                self.cfg,
            )

        self.assertEqual([request.method for request in requests], ["POST", "POST"])
        self.assertEqual(requests[0].url.path, "/v1/documents")
        self.assertEqual(json.loads(requests[0].content), {"title": "Spider-Man script"})
        self.assertTrue(all(
            request.headers["authorization"] == "Bearer private-token"
            for request in requests
        ))
        self.assertTrue(requests[1].url.path.endswith("/doc-1:batchUpdate"))
        self.assertEqual(
            json.loads(requests[1].content)["requests"][0]["insertText"],
            {"location": {"index": 1}, "text": "The requested text."},
        )
        self.assertEqual(
            json.loads(self.registry.read_text()),
            {"spider-man script": {"id": "doc-1", "title": "Spider-Man script"}},
        )
        artifact = Path(unquote(urlparse(result.artifacts[0]).path))
        self.assertEqual(artifact.read_text(), "The requested text.")
        self.assertIn("https://docs.google.com/document/d/doc-1/edit", result.summary)
        self.assertNotIn("private-token", result.summary)
        self.open_url_mock.assert_awaited_once_with(
            "https://docs.google.com/document/d/doc-1/edit")

    async def test_same_title_casefold_appends_without_creating_another_doc(self):
        requests = []
        client_factory = self._transport_client(requests)
        with patch.object(gdocs, "_client", side_effect=client_factory):
            first = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Write scene one", inputs={
                    "title": "Spider-Man script", "instruction": "Write scene one",
                    "open": False,
                }),
                self.cfg,
            )
            self.complete_mock.return_value = "Scene two."
            second = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Add scene two", inputs={
                    "title": "sPiDeR-mAn SCRIPT", "instruction": "Add scene two",
                    "open": False,
                }),
                self.cfg,
            )

        self.assertEqual(
            [request.method for request in requests],
            ["POST", "POST", "GET", "POST"],
        )
        self.assertEqual(
            json.loads(requests[-1].content)["requests"][0]["insertText"],
            {"location": {"index": 27}, "text": "\nScene two."},
        )
        self.assertEqual(
            json.loads(requests[-1].content)["writeControl"],
            {"requiredRevisionId": "r1"},
        )
        self.assertIn("The requested text.", self.complete_mock.await_args.args[0])
        self.assertIn("Added to", second.summary)
        self.assertTrue(first.artifacts)
        self.assertEqual(self.open_url_mock.await_count, 0)

    async def test_deleted_document_is_recreated(self):
        self.registry.write_text(json.dumps({
            "lost title": {"id": "deleted-doc", "title": "Lost title"},
        }))
        requests = []

        def respond(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(404, json={"error": "deleted"})
            if request.method == "POST" and request.url.path.endswith("/documents"):
                return httpx.Response(200, json={"documentId": "new-doc"})
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(respond)
        with patch.object(
            gdocs, "_client",
            side_effect=lambda: httpx.AsyncClient(transport=transport),
        ):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Start again", inputs={
                    "title": "Lost title", "instruction": "Start again", "open": False,
                }),
                self.cfg,
            )

        self.assertEqual([request.method for request in requests], ["GET", "POST", "POST"])
        self.assertIn("/new-doc/edit", result.summary)
        self.assertEqual(json.loads(self.registry.read_text())["lost title"]["id"], "new-doc")

    async def test_revision_conflict_fails_without_saving_artifact(self):
        self.registry.write_text(json.dumps({
            "existing doc": {"id": "doc-1", "title": "Existing doc"},
        }))
        requests = []

        def respond(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json={
                    "revisionId": "r1",
                    "body": {"content": [{
                        "paragraph": {"elements": [
                            {"textRun": {"content": "Existing text.\n"}}
                        ]},
                        "endIndex": 16,
                    }]},
                })
            return httpx.Response(400, json={"error": "revision conflict"})

        transport = httpx.MockTransport(respond)
        task = Task(capability="docs.google", prompt="Append", inputs={
            "title": "Existing doc", "instruction": "Add a sentence", "open": False,
        })
        with patch.object(
            gdocs, "_client",
            side_effect=lambda: httpx.AsyncClient(transport=transport),
        ):
            result = await gdocs.docs_google(task, self.cfg)

        self.assertEqual([request.method for request in requests], ["GET", "POST"])
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "The doc changed while I was writing; try again.")
        self.assertFalse((self.artifacts / task.id).exists())

    async def test_long_emoji_title_is_capped_to_100_utf8_bytes(self):
        title = "🦊" * 200
        client_factory = self._transport_client([])
        with patch.object(gdocs, "_client", side_effect=client_factory):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Write a story", inputs={
                    "title": title, "instruction": "Write a story", "open": False,
                }),
                self.cfg,
            )

        self.assertEqual(result.status, "ok")
        filename = Path(unquote(urlparse(result.artifacts[0]).path)).stem
        self.assertLessEqual(len(filename.encode("utf-8")), 100)

    async def test_artifact_write_failure_does_not_repeat_update(self):
        self.registry.write_text(json.dumps({
            "existing doc": {"id": "doc-1", "title": "Existing doc"},
        }))
        requests = []
        client_factory = self._transport_client(requests)
        write_text = Path.write_text

        def fail_artifact(path, data, *args, **kwargs):
            if path.suffix == ".md":
                raise OSError("artifact directory is read-only")
            return write_text(path, data, *args, **kwargs)

        with (
            patch.object(gdocs, "_client", side_effect=client_factory),
            patch.object(Path, "write_text", fail_artifact),
        ):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Append", inputs={
                    "title": "Existing doc", "instruction": "Add a line", "open": False,
                }),
                self.cfg,
            )

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.artifacts, [])
        batch_updates = [
            request for request in requests
            if request.method == "POST" and request.url.path.endswith(":batchUpdate")
        ]
        self.assertEqual(len(batch_updates), 1)

    async def test_table_text_is_in_prompt_and_local_copy(self):
        self.registry.write_text(json.dumps({
            "table doc": {"id": "doc-1", "title": "Table doc"},
        }))
        document = {
            "revisionId": "r-table",
            "body": {"content": [
                {
                    "paragraph": {"elements": [
                        {"textRun": {"content": "Top paragraph.\n"}}
                    ]},
                    "endIndex": 16,
                },
                {
                    "table": {"tableRows": [{
                        "tableCells": [
                            {"content": [{
                                "paragraph": {"elements": [
                                    {"textRun": {"content": "Left cell.\n"}}
                                ]},
                                "endIndex": 10,
                            }]},
                            {"content": [{
                                "paragraph": {"elements": [
                                    {"textRun": {"content": "Right cell.\n"}}
                                ]},
                                "endIndex": 11,
                            }]},
                        ],
                    }]},
                    "endIndex": 42,
                },
            ]},
        }
        requests = []

        def respond(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=document)
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(respond)
        with patch.object(
            gdocs, "_client",
            side_effect=lambda: httpx.AsyncClient(transport=transport),
        ):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Add a summary", inputs={
                    "title": "Table doc", "instruction": "Summarize the document",
                    "open": False,
                }),
                self.cfg,
            )

        prompt = self.complete_mock.await_args.args[0]
        for text in ("Top paragraph.", "Left cell.", "Right cell."):
            self.assertIn(text, prompt)
        self.assertEqual(
            json.loads(requests[-1].content)["requests"][0]["insertText"]
            ["location"]["index"],
            41,
        )
        artifact = Path(unquote(urlparse(result.artifacts[0]).path))
        saved = artifact.read_text()
        for text in ("Top paragraph.", "Left cell.", "Right cell."):
            self.assertIn(text, saved)

    async def test_missing_credentials_is_rejected_with_setup_hint(self):
        with (
            patch.object(gdocs.google_auth, "credentials", return_value=None),
            patch.object(gdocs, "_client") as client_factory,
        ):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Write a doc",
                     inputs={"title": "A doc"}), self.cfg)

        self.assertEqual(result.status, "rejected")
        self.assertIn("python -m alfred.google_auth", result.error)
        client_factory.assert_not_called()

    async def test_403_is_rejected_with_same_sign_in_hint(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(403, json={"error": "forbidden"})

        transport = httpx.MockTransport(respond)
        with patch.object(
            gdocs, "_client",
            side_effect=lambda: httpx.AsyncClient(transport=transport),
        ):
            result = await gdocs.docs_google(
                Task(capability="docs.google", prompt="Write a doc", inputs={
                    "title": "A doc", "instruction": "Write", "open": False,
                }),
                self.cfg,
            )

        self.assertEqual(result.status, "rejected")
        self.assertIn("python -m alfred.google_auth", result.error)
        self.assertNotIn("private-token", result.error)

    def test_manifest_and_handler_registry_include_both_capabilities(self):
        self.assertIn("media.play", MANIFEST)
        self.assertIn("docs.google", MANIFEST)
        self.assertTrue(MANIFEST["media.play"].owner_only)
        self.assertTrue(MANIFEST["docs.google"].owner_only)
        self.assertIn("media.play", INPUT_HINTS)
        self.assertIn("docs.google", INPUT_HINTS)
        self.assertIn("media.play", registered_capabilities())
        self.assertIn("docs.google", registered_capabilities())
