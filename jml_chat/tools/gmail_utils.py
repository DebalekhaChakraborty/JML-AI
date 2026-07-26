from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from google.auth.transport.requests import Request  # type: ignore
from google.oauth2.credentials import Credentials  # type: ignore
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore
from googleapiclient.discovery import build  # type: ignore

# Scope just for sending email
SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

# Token + credentials paths (same style as servicedesk agent)
TOKEN_PATH = Path(os.path.expanduser("~/.credentials/gmail_token.json"))
CREDENTIALS_PATH = Path("credentials.json")


def get_gmail_service() -> Optional[object]:
    """
    Authenticate and create a Gmail service object.
    Reuses the same pattern as adk-servicedesk-agent.
    """
    creds = None

    # 1) Try existing token
    if TOKEN_PATH.exists():
        try:
            data = json.loads(TOKEN_PATH.read_text())
            creds = Credentials.from_authorized_user_info(data, SCOPES)
        except Exception as e:
            print(f"[gmail_utils] Failed to load token from {TOKEN_PATH}: {e}")
            creds = None

    # 2) Refresh or run OAuth flow if needed
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:
                print(f"[gmail_utils] Failed to refresh Gmail token: {e}")
                creds = None

        if not creds or not creds.valid:
            if not CREDENTIALS_PATH.exists():
                print(
                    f"[gmail_utils] Error: {CREDENTIALS_PATH} not found. "
                    "Please place your OAuth client JSON here."
                )
                return None

            flow = InstalledAppFlow.from_client_secrets_file(
                CREDENTIALS_PATH,
                SCOPES,
            )
            creds = flow.run_local_server(port=0)

        # 3) Save token for future runs
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_text(creds.to_json())

    # 4) Build and return Gmail service
    return build("gmail", "v1", credentials=creds)
