"""Local file work, restricted to folders the owner has approved."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from pathlib import Path

from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok, refuse
from alfred.worker.handlers.oscontrol import PROTECTED_PATHS

NO_APPROVED_FOLDERS = (
    "No approved folders yet. Add one under Devices & Permissions → Approved folders."
)
MAX_READ_BYTES = 200 * 1024
MAX_TEXT_BYTES = 1024 * 1024
MAX_SEARCH_RESULTS = 50
MAX_SCANNED_FILES = 5000
UTF8_CHECK_CHUNK_CHARS = 64 * 1024
_XATTR_UNSUPPORTED = {
    code
    for code in (
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if code is not None
}


def is_protected_path(path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(Path.home().resolve()).as_posix()
    except (OSError, ValueError, RuntimeError):
        return False
    return any(
        relative == protected
        or relative.startswith(protected.rstrip("/") + "/")
        for protected in PROTECTED_PATHS
    )


# Alfred's own code and his own folder (~/.alfred: settings, memory, the
# key to his message bus) are never his to write, even inside a folder the
# owner approved: whatever keeps him in check must sit outside his reach.
# He may still read his code; the owner changes it, not him.
CODE_ROOT = Path(__file__).resolve().parents[3]


def is_his_own(path: Path) -> bool:
    """True for anything a write to would change Alfred himself."""
    try:
        resolved = path.resolve()
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return True
    own = [home / ".alfred"]
    if CODE_ROOT != home and CODE_ROOT.parent != CODE_ROOT:
        own.append(CODE_ROOT)
    return any(_inside(resolved, root) for root in own)


def _refuse_his_own(path: Path) -> None:
    if is_his_own(path):
        raise ValueError(
            f"{path} is part of Alfred himself; he doesn't change his own code "
            "or settings. Edit it yourself if it needs changing.")


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.relative_to(folder)
        return True
    except ValueError:
        return False


def _approved_roots(folders: list[str]) -> list[Path]:
    roots = []
    for folder in folders:
        if not isinstance(folder, str) or not folder.strip():
            continue
        root = Path(folder).expanduser()
        try:
            if root.resolve() == root:
                roots.append(root)
        except (OSError, RuntimeError):
            continue
    return roots


def _resolve_inside(raw: str, folders: list[str]) -> Path:
    if not folders:
        raise ValueError(NO_APPROVED_FOLDERS)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("path is required")
    roots = _approved_roots(folders)
    if not roots:
        raise ValueError(NO_APPROVED_FOLDERS)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = roots[0] / path
    path = path.resolve()
    if not any(_inside(path, folder) for folder in roots):
        raise ValueError(f"{raw} is outside the approved folders")
    if is_protected_path(path):
        raise ValueError(f"{path} is protected")
    return path


def _symlink_inside(raw: str, folders: list[str]) -> Path | None:
    roots = _approved_roots(folders)
    if not roots:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = roots[0] / path
    path = Path(os.path.abspath(path))
    if path.is_symlink() and any(_inside(path, root) for root in roots):
        return path
    return None


def _walk_files(root: Path):
    if root.is_file():
        yield root
        return
    for current, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(
            name for name in directories if not name.startswith("."))
        for name in sorted(names):
            yield Path(current) / name


def _folders(task: Task) -> list[str]:
    folders = task.inputs.get("_folders")
    return folders if isinstance(folders, list) else []


def _text_value(task: Task, name: str, default: str = "") -> str | None:
    value = task.inputs.get(name, default)
    if not isinstance(value, str):
        return None
    return value


def _occurrences(text: str, value: str) -> int:
    if not value:
        return 0
    count = 0
    start = 0
    while (index := text.find(value, start)) >= 0:
        count += 1
        if count > 1:
            return count
        start = index + 1
    return count


def _normalized_span_to_original(
    text: str, start: int, end: int
) -> tuple[int, int]:
    pos = 0
    removed = 0
    orig_start: int | None = None
    while True:
        crlf = text.find("\r\n", pos)
        if orig_start is None and (crlf == -1 or crlf - removed >= start):
            orig_start = start + removed
        if crlf == -1 or crlf - removed >= end:
            assert orig_start is not None
            return orig_start, end + removed
        removed += 1
        pos = crlf + 2


def _replace_unique(text: str, old: str, new: str) -> tuple[int, str | None]:
    if not old:
        return 0, None
    if "\r\n" not in text and "\r\n" not in old:
        count = _occurrences(text, old)
        if count != 1:
            return count, None
        start = text.find(old)
        return 1, text[:start] + new + text[start + len(old):]

    normalized = text.replace("\r\n", "\n")
    normalized_old = old.replace("\r\n", "\n")
    count = _occurrences(normalized, normalized_old)
    if count != 1:
        return count, None
    match_start = normalized.find(normalized_old)
    match_end = match_start + len(normalized_old)
    orig_start, orig_end = _normalized_span_to_original(
        text, match_start, match_end)
    matched_span = text[orig_start:orig_end]
    replacement = new
    if "\n" in new and "\r\n" not in new:
        span_crlfs = matched_span.count("\r\n")
        span_lfs = matched_span.count("\n")
        crlf_count = len(text) - len(normalized)
        span_is_pure_crlf = span_crlfs > 0 and span_lfs == span_crlfs
        file_is_pure_crlf = (
            span_lfs == 0
            and crlf_count > 0
            and normalized.count("\n") == crlf_count
        )
        if span_is_pure_crlf or file_is_pure_crlf:
            replacement = new.replace("\n", "\r\n")
    return 1, text[:orig_start] + replacement + text[orig_end:]


def _copy_user_xattrs(source: Path, target: Path) -> None:
    if not (
        hasattr(os, "listxattr")
        and hasattr(os, "getxattr")
        and hasattr(os, "setxattr")
    ):
        return
    try:
        names = os.listxattr(source)
    except OSError as exc:
        if exc.errno in _XATTR_UNSUPPORTED:
            return
        raise
    for name in names:
        if not name.startswith("user."):
            continue
        value = os.getxattr(source, name)
        os.setxattr(target, name, value)


def _atomic_write_text(path: Path, content: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, temporary_name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(temporary_name)
    try:
        output = os.fdopen(fd, "w", encoding="utf-8", newline="")
        fd = -1
        with output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        _copy_user_xattrs(path, temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _find(task: Task, folders: list[str]) -> TaskResult:
    query = _text_value(task, "query")
    if query is None or not query.strip():
        return fail(task, "query is required")
    needle = query.strip().casefold()
    raw_path = _text_value(task, "path")
    if raw_path is None:
        return fail(task, "path must be a string")
    try:
        roots = (
            [_resolve_inside(raw_path, folders)]
            if raw_path.strip()
            else [_resolve_inside(folder, folders) for folder in folders]
        )
    except (ValueError, OSError, RuntimeError) as exc:
        return fail(task, str(exc))
    if not roots:
        return fail(task, NO_APPROVED_FOLDERS)
    if any(not root.exists() or not (root.is_dir() or root.is_file())
           for root in roots):
        return fail(task, "the search path does not exist")

    matches: list[str] = []
    seen: set[str] = set()
    scanned = 0
    for root in roots:
        for candidate in _walk_files(root):
            if scanned >= MAX_SCANNED_FILES:
                break
            scanned += 1
            try:
                candidate = candidate.resolve()
                if not _inside(candidate, root) or is_protected_path(candidate):
                    continue
                key = str(candidate)
                if key in seen or not candidate.is_file():
                    continue
                seen.add(key)
                matched = needle in candidate.name.casefold()
                if not matched and candidate.stat().st_size <= MAX_TEXT_BYTES:
                    with candidate.open("rb") as source:
                        content = source.read(MAX_TEXT_BYTES + 1)
                    if len(content) <= MAX_TEXT_BYTES and b"\x00" not in content:
                        matched = needle in content.decode(
                            "utf-8", errors="replace").casefold()
                if matched:
                    matches.append(key)
                    if len(matches) >= MAX_SEARCH_RESULTS:
                        break
            except (OSError, RuntimeError):
                continue
            if scanned >= MAX_SCANNED_FILES or len(matches) >= MAX_SEARCH_RESULTS:
                break
        if scanned >= MAX_SCANNED_FILES or len(matches) >= MAX_SEARCH_RESULTS:
            break

    summary = (
        "No files matched."
        if not matches
        else "Found files:\n" + "\n".join(matches)
    )
    return ok(task, summary, data={"matches": matches})


@handler("files.local")
async def files_local(task: Task, _cfg: dict) -> TaskResult:
    action = task.inputs.get("action")
    folders = _folders(task)
    try:
        if action == "find":
            return _find(task, folders)
        path = _resolve_inside(_text_value(task, "path") or "", folders)
        if action == "read":
            if not path.is_file():
                return fail(task, f"{path} is not a file")
            size = path.stat().st_size
            if size > MAX_READ_BYTES:
                return fail(
                    task,
                    f"{path} is too large to read ({size} bytes; "
                    f"limit {MAX_READ_BYTES}).",
                )
            with path.open("rb") as source:
                content = source.read(MAX_READ_BYTES + 1)
            if len(content) > MAX_READ_BYTES:
                size = path.stat().st_size
                return fail(
                    task,
                    f"{path} is too large to read ({size} bytes; "
                    f"limit {MAX_READ_BYTES}).",
                )
            return ok(
                task, content.decode("utf-8", errors="replace"),
                data={"path": str(path)})
        if action in ("create", "append"):
            _refuse_his_own(path)
        if action == "create":
            content = _text_value(task, "content")
            if content is None:
                return fail(task, "content must be a string")
            if path.exists():
                return fail(
                    task,
                    f"{path} already exists; changing it needs your OK",
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            path = _resolve_inside(_text_value(task, "path") or "", folders)
            try:
                with path.open("x", encoding="utf-8") as output:
                    output.write(content)
            except FileExistsError:
                return fail(
                    task,
                    f"{path} already exists; changing it needs your OK",
                )
            return ok(task, f"Created {path}.", data={"path": str(path)})
        if action == "append":
            content = _text_value(task, "content")
            if content is None:
                return fail(task, "content must be a string")
            if not path.is_file():
                return fail(task, f"{path} is not an existing file")
            needs_newline = False
            with path.open("rb") as source:
                source.seek(0, os.SEEK_END)
                if source.tell():
                    source.seek(-1, os.SEEK_END)
                    needs_newline = source.read(1) != b"\n"
            with path.open("a", encoding="utf-8") as output:
                if needs_newline:
                    output.write("\n")
                output.write(content)
            return ok(task, f"Added to {path}.", data={"path": str(path)})
        return fail(task, f"unknown files.local action {action!r}")
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return fail(task, str(exc))


def describe_action(action: str, inputs: dict) -> str:
    path = str(inputs.get("path", ""))
    if action == "delete":
        return f"Delete file {path}"
    if action == "overwrite":
        return f"Overwrite {path}"
    if action == "replace":
        return f"Replace text in {path}"
    if action == "rename":
        return f"Rename {path} → {inputs.get('to', '')}"
    return f"Change file {path}"


@handler("files.change")
async def files_change(task: Task, _cfg: dict) -> TaskResult:
    inputs = task.inputs
    action = inputs.get("action")
    if inputs.get("_approved") is not True:
        return refuse(
            task,
            "files.change without owner approval; this task should have been "
            "parked as a pending action, not dispatched",
        )
    if not task.idempotency_key:
        return fail(task, "refusing a file change without an idempotency_key")

    folders = _folders(task)
    try:
        raw_path = inputs.get("path")
        if not isinstance(raw_path, str):
            return fail(task, "path must be a string")
        if action in ("delete", "rename"):
            symlink = _symlink_inside(raw_path, folders)
            if symlink is not None:
                return fail(
                    task,
                    f"{symlink} is a symlink; Alfred won't delete or rename links",
                )
        path = _resolve_inside(raw_path, folders)
        _refuse_his_own(path)
        if action == "rename" and isinstance(inputs.get("to"), str):
            _refuse_his_own(_resolve_inside(inputs["to"], folders))
        if action == "replace":
            old, new = inputs.get("old"), inputs.get("new")
            if not isinstance(old, str) or not isinstance(new, str):
                return fail(task, "old and new must be strings")
            if not path.is_file():
                return fail(task, f"{path} is not an existing file")
            try:
                with path.open("r", encoding="utf-8", newline="") as source:
                    text = source.read()
            except UnicodeDecodeError:
                return fail(task, f"{path} isn't UTF-8 text; not editing it")
            count, updated = _replace_unique(text, old, new)
            if count != 1 or updated is None:
                return fail(
                    task, f"old text must occur exactly once (found {count})")
            _atomic_write_text(path, updated)
            return ok(task, f"Replaced text in {path}.")
        if action == "overwrite":
            content = inputs.get("content")
            if not isinstance(content, str):
                return fail(task, "content must be a string")
            if not path.is_file():
                return fail(task, f"{path} is not an existing file")
            try:
                with path.open("r", encoding="utf-8", newline="") as source:
                    while source.read(UTF8_CHECK_CHUNK_CHARS):
                        pass
            except UnicodeDecodeError:
                return fail(task, f"{path} isn't UTF-8 text; not editing it")
            _atomic_write_text(path, content)
            return ok(task, f"Overwrote {path}.")
        if action == "delete":
            if path.is_dir():
                return fail(task, "refusing to delete a directory")
            if not path.is_file():
                return fail(task, f"{path} is not an existing file")
            path.unlink()
            return ok(task, f"Deleted {path}.")
        if action == "rename":
            destination_raw = inputs.get("to")
            if not isinstance(destination_raw, str):
                return fail(task, "to must be a string")
            destination = _resolve_inside(destination_raw, folders)
            if not path.is_file():
                return fail(task, f"{path} is not an existing file")
            if destination.exists():
                return fail(task, f"{destination} already exists")
            if not destination.parent.is_dir():
                return fail(task, f"{destination.parent} is not a directory")
            path.rename(destination)
            return ok(task, f"Renamed {path} to {destination}.")
        return fail(task, f"unknown files.change action {action!r}")
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return fail(task, str(exc))
