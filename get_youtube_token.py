"""
Run this script ONCE on your local machine to get a YouTube OAuth token.
Then paste the output JSON into your GitHub secret YOUTUBE_TOKEN_JSON.

Requirements:
    pip install google-auth-oauthlib google-api-python-client

Usage:
    python get_youtube_token.py --client-secrets client_secrets.json

You need a client_secrets.json from Google Cloud Console:
  1. Go to https://console.cloud.google.com/
  2. APIs & Services → Credentials → Create OAuth 2.0 Client ID (Desktop app)
  3. Download the JSON and save it as client_secrets.json next to this script
"""

import argparse
import json
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--client-secrets", default="client_secrets.json")
    args = parser.parse_args()

    secrets_path = Path(args.client_secrets)
    if not secrets_path.exists():
        print(f"ERROR: {secrets_path} not found.")
        print("Download it from Google Cloud Console → APIs & Services → Credentials → OAuth 2.0 Client IDs")
        return

    flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), scopes=SCOPES)
    creds = flow.run_local_server(port=0)

    token_data = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": list(creds.scopes),
    }

    output = json.dumps(token_data, indent=2)
    print("\n" + "=" * 60)
    print("Copy the JSON below into your GitHub secret YOUTUBE_TOKEN_JSON:")
    print("=" * 60)
    print(output)
    print("=" * 60)

    Path("youtube_token.json").write_text(output)
    print("\nAlso saved to youtube_token.json for local testing.")


if __name__ == "__main__":
    main()
