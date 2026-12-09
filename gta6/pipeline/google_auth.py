"""Google OAuth for the channel account: YouTube upload and management (plus Drive only for the optional drop folder)."""
from __future__ import annotations

import os
from pathlib import Path

# YouTube only. A channel that's a Brand Account (like GTA VI Pro Max) can't grant Google Drive, and asking for it
# makes Google refuse the whole sign-in ("Service unavailable"). Drive is only added for the optional drop folder.
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
SCOPES = YOUTUBE_SCOPES          # kept for older imports


def scopes(s) -> list[str]:
    return YOUTUBE_SCOPES + ([DRIVE_SCOPE] if s.c("drive.drop_folder_id") else [])


class AuthMissing(RuntimeError):
    pass


def token_path(s) -> Path:
    return s.secrets_dir / "google-token.json"


def credentials(s):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    path = token_path(s)
    if not path.exists():
        raise AuthMissing(f"no Google token at {path}: run `python -m pipeline auth` once")
    creds = Credentials.from_authorized_user_file(str(path))      # whatever this sign-in was granted
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _save(path, creds.to_json())
        else:
            raise AuthMissing("Google token is invalid: run `python -m pipeline auth` again")
    return creds


def authorize(s, client_secret: Path, no_browser: bool = False, port: int = 8765) -> Path:
    """Interactive one-time consent. Saves a refresh token so the server can post without you."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    import errno

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), scopes(s))
    kw = dict(open_browser=not no_browser, access_type="offline", prompt="consent",
              authorization_prompt_message="Open this link in your browser and allow access:\n{url}\n")
    try:
        creds = flow.run_local_server(port=port, **kw)
    except OSError as e:
        # Port taken (often an earlier sign-in that's still waiting). With a browser on this machine any free port
        # works; over an SSH tunnel (--no-browser) the port has to match the tunnel, so stop and say so.
        if e.errno != errno.EADDRINUSE or no_browser:
            raise
        creds = flow.run_local_server(port=0, **kw)
    path = token_path(s)
    _save(path, creds.to_json())
    return path


def _save(path: Path, text: str) -> None:
    path.write_text(text)
    os.chmod(path, 0o600)


def youtube(s):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=credentials(s), cache_discovery=False)


def drive(s):
    from googleapiclient.discovery import build
    return build("drive", "v3", credentials=credentials(s), cache_discovery=False)
