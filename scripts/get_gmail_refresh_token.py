#!/usr/bin/env python3
"""Helper to obtain a Gmail API OAuth2 refresh token for GitHub Secrets.

Run locally with a Desktop App OAuth client JSON downloaded from Google Cloud Console:
    python scripts/get_gmail_refresh_token.py --client-secrets client_secret.json

Store the printed GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, and GMAIL_REFRESH_TOKEN
values in GitHub Repo Settings -> Secrets and variables -> Actions.
Never commit client_secret.json or token output to git.
"""

from __future__ import annotations

import argparse
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Gmail API refresh token for Tahoe Roof Snow Load.")
    parser.add_argument(
        "--client-secrets",
        required=True,
        help="Path to downloaded Google Cloud OAuth2 Desktop client_secret.json file.",
    )
    args = parser.parse_args()

    flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    if not creds.refresh_token:
        print("Error: No refresh token returned. Re-run with prompt='consent' or revoke prior app access.", file=sys.stderr)
        return 1

    print("\nCopy these three values into GitHub Repository Secrets:")
    print(f"GMAIL_CLIENT_ID={creds.client_id}")
    print(f"GMAIL_CLIENT_SECRET={creds.client_secret}")
    print(f"GMAIL_REFRESH_TOKEN={creds.refresh_token}")
    print("\nRemember to also set REPORT_TO_EMAIL and DASHBOARD_URL secrets.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
