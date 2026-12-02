"""Write or append to owner-created Google Docs."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import quote

import httpx

from alfred import google_auth, llm
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok, refuse
from alfred.worker.handlers.web import open_url

REGISTRY = Path("~/.alfred/google_docs.json").expanduser()
DOCUMENTS_URL = "https://docs.googleapis.com/v1/documents"
SIGNIN_HINT = (
    "Google isn't signed in on this machine yet. "
    "Run `python -m alfred.google_auth` here once."
)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient()


def _load_registry() -> dict:
    try:
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_registry(registry: dict) -> None:
    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _document_text(document: dict) -> tuple[str, int]:
    content = (document.get("body") or {}).get("content") or []

    def collect(elements: list[dict]) -> str:
        pieces = []
        for item in elements:
            paragraph = item.get("paragraph") or {}
            for element in paragraph.get("elements") or []:
                text_run = element.get("textRun") or {}
                text = text_run.get("content")
                if isinstance(text, str):
                    pieces.append(text)
            table = item.get("table") or {}
            for row in table.get("tableRows") or []:
                for cell in row.get("tableCells") or []:
                    pieces.append(collect(cell.get("content") or []))
        return "".join(pieces)

    end = content[-1].get("endIndex", 1) if content else 1
    return collect(content), end


def _safe_title(title: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")
    safe = safe or "Google Doc"
    while len(safe.encode("utf-8")) > 100:
        safe = safe[:-1]
    return safe


def _status_failure(task: Task, response: httpx.Response) -> TaskResult | None:
    if response.status_code in (401, 403):
        return refuse(task, SIGNIN_HINT)
    if response.is_error:
        return fail(task, f"Google Docs request failed with HTTP {response.status_code}.")
    return None


def _generation_prompt(instruction: str, current_text: str | None) -> str:
    prompt = (
        "Write in whatever form the instruction asks for (for example, a "
        "screenplay). Output only the document text, with no commentary or "
        "Markdown fences.\n\nInstruction:\n"
        + instruction
    )
    if current_text is not None:
        prompt = (
            prompt
            + "\n\nCurrent document:\n"
            + current_text
            + "\n\nWrite only the new text to add after the current document."
        )
    return prompt


@handler("docs.google")
async def docs_google(task: Task, cfg: dict) -> TaskResult:
    title = task.inputs.get("title")
    if not isinstance(title, str) or not title.strip():
        return refuse(task, "Provide a title for the Google Doc.")
    title = title.strip()
    instruction = task.inputs.get("instruction") or task.prompt
    if not isinstance(instruction, str) or not instruction.strip():
        return refuse(task, "Provide an instruction for the Google Doc.")
    should_open = task.inputs.get("open", True)
    if not isinstance(should_open, bool):
        return refuse(task, "The open input must be true or false.")

    creds = await asyncio.to_thread(google_auth.credentials)
    if not creds:
        return refuse(task, SIGNIN_HINT)
    headers = {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json",
    }
    registry = _load_registry()
    key = title.casefold()
    entry = registry.get(key)
    doc_id = str(entry.get("id", "")) if isinstance(entry, dict) else ""
    existed = bool(doc_id)
    current_text: str | None = None
    insert_index = 1
    revision_id: str | None = None

    try:
        async with _client() as client:
            if doc_id:
                url = f"{DOCUMENTS_URL}/{quote(doc_id, safe='')}"
                response = await client.get(url, headers=headers)
                if response.status_code == 404:
                    registry.pop(key, None)
                    _save_registry(registry)
                    entry = None
                    doc_id = ""
                    existed = False
                else:
                    failure = _status_failure(task, response)
                    if failure:
                        return failure
                    document = response.json()
                    revision_id = document.get("revisionId")
                    if not isinstance(revision_id, str) or not revision_id:
                        revision_id = None
                    current_text, end = _document_text(document)
                    if not isinstance(end, int):
                        return fail(task, "Google Docs returned an invalid document end index.")
                    insert_index = end - 1

            if not doc_id:
                response = await client.post(
                    DOCUMENTS_URL,
                    headers=headers,
                    json={"title": title},
                )
                failure = _status_failure(task, response)
                if failure:
                    return failure
                doc_id = response.json().get("documentId", "")
                if not doc_id:
                    return fail(task, "Google Docs did not return a document ID.")
                registry[key] = {"id": doc_id, "title": title}
                _save_registry(registry)

            try:
                new_text = (await llm.complete(
                    _generation_prompt(instruction.strip(), current_text), cfg,
                )).strip()
            except Exception:
                return fail(task, "Could not generate the Google Docs text.")
            if not new_text:
                return fail(task, "Google Docs text generation returned no text.")

            text_to_insert = ("\n" if existed else "") + new_text
            batch_url = f"{DOCUMENTS_URL}/{quote(doc_id, safe='')}:batchUpdate"
            batch_body = {"requests": [{
                "insertText": {
                    "location": {"index": insert_index},
                    "text": text_to_insert,
                }
            }]}
            if revision_id:
                batch_body["writeControl"] = {
                    "requiredRevisionId": revision_id,
                }
            response = await client.post(
                batch_url,
                headers=headers,
                json=batch_body,
            )
            if revision_id and response.status_code == 400:
                return fail(task, "The doc changed while I was writing; try again.")
            failure = _status_failure(task, response)
            if failure:
                return failure
    except httpx.HTTPError:
        return fail(task, "Google Docs request failed before receiving an HTTP status.")
    except (ValueError, KeyError, TypeError):
        return fail(task, "Google Docs returned an invalid response.")

    full_text = (
        (current_text + "\n" + new_text) if existed and current_text is not None
        else new_text
    )
    artifacts = []
    try:
        directory = Path(cfg["core"]["artifact_dir"]).expanduser() / task.id
        directory.mkdir(parents=True, exist_ok=True)
        artifact = directory / f"{_safe_title(title)}.md"
        artifact.write_text(full_text, encoding="utf-8")
        artifacts.append(artifact.resolve().as_uri())
    except OSError:
        pass

    edit_url = f"https://docs.google.com/document/d/{doc_id}/edit"
    if should_open:
        await open_url(edit_url)
    action = "Added to" if existed else "Started"
    return ok(
        task,
        f'{action} "{title}" in Google Docs ({len(full_text.split())} words): {edit_url}',
        artifacts=artifacts,
    )
