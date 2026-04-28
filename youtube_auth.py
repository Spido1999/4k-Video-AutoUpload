"""
Run this ONCE locally to authorize your YouTube account.
It will open a browser, ask you to sign in to Google, then save
youtube_token.json in this folder.  The bot reads that file at runtime.

Usage:
    pip install google-auth-oauthlib
    python youtube_auth.py

You need a client_secret.json downloaded from Google Cloud Console:
  1. Go to https://console.cloud.google.com/
  2. Create a project -> Enable "YouTube Data API v3"
  3. Credentials -> Create OAuth 2.0 Client ID (Desktop app)
  4. Download JSON -> rename it client_secret.json -> place it here
"""

import json
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
CLIENT_SECRET = Path("client_secret.json")
TOKEN_FILE    = Path("youtube_token.json")


def main():
    if not CLIENT_SECRET.exists():
        raise FileNotFoundError(
            "client_secret.json not found.\n"
            "Download it from Google Cloud Console -> Credentials -> OAuth 2.0 Client IDs."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
    creds = flow.run_local_server(port=0)

    TOKEN_FILE.write_text(creds.to_json())
    print(f"Authorization successful! Token saved to {TOKEN_FILE}")
    print("Keep this file secret - do NOT commit it to git.")


if __name__ == "__main__":
    main()
