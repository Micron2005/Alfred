"""Private-file creation for sensitive local material."""

from __future__ import annotations

import csv
import io
import os
import subprocess
from pathlib import Path


class KeyProtectionError(RuntimeError):
    pass


def _is_windows() -> bool:
    return os.name == "nt"


def _short_reason(value: object) -> str:
    if isinstance(value, subprocess.CompletedProcess):
        reason = (value.stderr or value.stdout or
                  f"command exited with status {value.returncode}")
    else:
        reason = str(value)
    return reason.strip().splitlines()[0][:160] or "unknown error"


def _error(path: Path, reason: object) -> KeyProtectionError:
    return KeyProtectionError(
        f"couldn't make {path.name} private on this machine: "
        f"{_short_reason(reason)}"
    )


def restrict_to_owner(path: Path) -> None:
    if not _is_windows():
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise _error(path, exc) from exc
        return

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        whoami = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        if whoami.returncode != 0:
            raise _error(path, whoami)
        try:
            fields = next(csv.reader(io.StringIO(whoami.stdout or "")), [])
        except csv.Error as exc:
            raise _error(path, exc) from exc
        sid = fields[1].strip() if len(fields) > 1 else ""
        if not sid.startswith("S-1-"):
            raise _error(path, "whoami returned no valid user SID")

        result = subprocess.run(
            [
                "icacls", str(path), "/inheritance:r", "/grant:r",
                f"*{sid}:F",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        if result.returncode != 0:
            raise _error(path, result)
    except KeyProtectionError:
        raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _error(path, exc) from exc


def create_private_file(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600,
        )
        os.close(fd)
        restrict_to_owner(temporary)
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
