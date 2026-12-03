"""Local storage for the shared machine-network password."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def token_path(cfg: dict) -> Path:
    return Path(cfg.get("bus", {}).get(
        "token_file", "~/.alfred/bus_token")).expanduser()


def load_token(cfg: dict) -> str | None:
    token = os.environ.get("ALFRED_BUS_TOKEN")
    if token:
        return token
    try:
        token = token_path(cfg).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def save_token(cfg: dict, token: str) -> None:
    path = token_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(token)
    os.chmod(path, 0o600)


def ensure_token(cfg: dict) -> str:
    token = load_token(cfg)
    if token is None:
        token = secrets.token_urlsafe(18)
        save_token(cfg, token)
    return token
