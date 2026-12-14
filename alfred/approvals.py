"""Ed25519 approval signatures for gated worker capabilities."""

from __future__ import annotations

import base64
import binascii
import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from alfred import secure_file
from alfred.contracts import Task

KeyProtectionError = secure_file.KeyProtectionError

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey, Ed25519PublicKey,
    )

GATED_CAPABILITIES = frozenset({"os.apply", "ui.act", "files.change"})


def _key_paths(cfg: dict) -> tuple[Path, Path]:
    directory = Path(cfg["core"]["state_db"]).expanduser().parent
    settings = cfg.get("approvals") or {}
    private_path = Path(
        settings.get("key_file") or directory / "approval_key"
    ).expanduser()
    public_path = Path(
        settings.get("public_key_file") or directory / "brain_public_key"
    ).expanduser()
    return private_path, public_path


def _public_key_bytes(private_key: Ed25519PrivateKey) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def _write_public_key(path: Path, public_key: bytes) -> str:
    encoded = base64.b64encode(public_key).decode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encoded + "\n", encoding="ascii")
    return encoded


def ensure_signing_key(cfg: dict) -> Ed25519PrivateKey:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_path, public_path = _key_paths(cfg)
    if private_path.exists():
        raw = private_path.read_bytes()
        if raw and len(raw) != 32:
            raise KeyProtectionError(
                "approval_key is damaged; delete it to make a new one")
    else:
        raw = b""
    if raw:
        key = Ed25519PrivateKey.from_private_bytes(raw)
    else:
        key = Ed25519PrivateKey.generate()
        raw = key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
    secure_file.create_private_file(private_path, raw)

    public_key = _public_key_bytes(key)
    encoded = base64.b64encode(public_key).decode("ascii")
    try:
        current = public_path.read_text(encoding="ascii").strip()
    except OSError:
        current = None
    if current != encoded:
        _write_public_key(public_path, public_key)
    return key


def brain_public_key_b64(cfg: dict) -> str:
    key = ensure_signing_key(cfg)
    return base64.b64encode(_public_key_bytes(key)).decode("ascii")


def save_public_key(cfg: dict, b64: str) -> None:
    if not isinstance(b64, str):
        raise ValueError("invalid Ed25519 public key")
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("invalid Ed25519 public key") from exc
    if len(raw) != 32:
        raise ValueError("invalid Ed25519 public key")
    _, public_path = _key_paths(cfg)
    _write_public_key(public_path, raw)


def load_public_key(cfg: dict) -> Ed25519PublicKey | None:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        if "ALFRED_BRAIN_KEY" in os.environ:
            encoded = os.environ["ALFRED_BRAIN_KEY"]
        else:
            _, public_path = _key_paths(cfg)
            encoded = public_path.read_text(encoding="ascii").strip()
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) != 32:
            return None
        return Ed25519PublicKey.from_public_bytes(raw)
    except Exception:
        return None


def _payload(task: Task, exp: float) -> bytes:
    return json.dumps(
        {
            "v": 1,
            "id": task.id,
            "capability": task.capability,
            "target": (task.target or "").casefold(),
            "idempotency_key": task.idempotency_key,
            "attempt": task.attempt,
            "prompt": task.prompt,
            "inputs": task.inputs,
            "exp": exp,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()


def sign(
    task: Task,
    key: Ed25519PrivateKey,
    ttl_s: int = 600,
    now: float | None = None,
) -> None:
    exp = float(time.time() if now is None else now) + ttl_s
    signature = key.sign(_payload(task, exp))
    task.approval = {
        "v": 1,
        "exp": exp,
        "sig": base64.b64encode(signature).decode("ascii"),
    }


def refusal(
    task: Task,
    cfg: dict,
    worker_id: str | None = None,
    now: float | None = None,
) -> str | None:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return "approvals need the 'cryptography' package on this machine"

    approval = task.approval
    if not isinstance(approval, dict) or not approval:
        return "not approved by Alfred's brain"
    public_key = load_public_key(cfg)
    if public_key is None:
        return (
            "this machine has no copy of Alfred's approval key; "
            "rejoin with --brain-key from Alfred's page"
        )

    try:
        exp = approval["exp"]
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            raise ValueError("invalid expiry")
        exp = float(exp)
    except (KeyError, TypeError, ValueError):
        return "approval expired; approve it again"
    if exp <= (time.time() if now is None else now):
        return "approval expired; approve it again"

    try:
        if approval.get("v") != 1:
            raise InvalidSignature
        signature = base64.b64decode(approval["sig"], validate=True)
        if not isinstance(public_key, Ed25519PublicKey):
            raise InvalidSignature
        public_key.verify(signature, _payload(task, exp))
    except Exception:
        return "approval signature doesn't match; not issued by Alfred's brain"

    target = task.target or ""
    if worker_id is not None and target.casefold() != worker_id.casefold():
        return f"approved for {target}, not this machine"
    return None
