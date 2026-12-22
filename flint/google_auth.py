"""Owner-authorized OAuth for Google Docs created by Flint."""

from __future__ import annotations

import os
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
CLIENT = Path("~/.flint/google_client.json").expanduser()
TOKEN = Path("~/.flint/google_token.json").expanduser()

SETUP_STEPS = """Google Docs setup:
1. At console.cloud.google.com, create a project and enable the Google Docs API.
2. Under OAuth consent screen, choose External and add yourself as a test user.
3. Under Credentials, create an OAuth client ID of type "Desktop app" and download the JSON.
4. Save the JSON as ~/.flint/google_client.json on the Zenbook.
5. On the Zenbook, run python -m flint.google_auth and sign in.
"""


def _save_token(credentials: Credentials) -> None:
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(credentials.to_json())
    os.chmod(TOKEN, 0o600)


def credentials() -> Credentials | None:
    """Load a usable local token, refreshing and persisting it when needed."""
    if not TOKEN.is_file():
        return None
    try:
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
        if creds.expired:
            if not creds.refresh_token:
                return None
            creds.refresh(Request())
            _save_token(creds)
        return creds if creds.valid else None
    except Exception:
        return None


def main() -> None:
    if not CLIENT.is_file():
        print(SETUP_STEPS, end="")
        raise SystemExit(1)
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
    creds = flow.run_local_server(port=0)
    _save_token(creds)
    print("Signed in. Flint can now write Google Docs on this machine.")


if __name__ == "__main__":
    import flint
    flint.carry_over()
    main()
