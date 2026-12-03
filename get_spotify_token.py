"""One-time helper to exchange a Spotify OAuth code for a refresh token.

This script reads SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET from your local
.env file (without printing them) and prints the SPOTIFY_REFRESH_TOKEN line
for you to paste into .env.
"""

import base64
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from dotenv import load_dotenv

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = "playlist-read-private playlist-read-collaborative"


def extract_code(user_input: str) -> str:
    """Accept either a raw Spotify code or the full callback URL."""
    text = user_input.strip()
    if "code=" in text:
        parsed = urlparse(text)
        codes = parse_qs(parsed.query).get("code")
        if codes:
            return codes[0].strip()
        # Handle someone pasting just "code=AQD..."
        codes = parse_qs(text).get("code")
        if codes:
            return codes[0].strip()
    return text


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
) -> dict:
    """Exchange a one-time Spotify authorization code for OAuth tokens."""
    credentials = f"{client_id}:{client_secret}".encode("utf-8")
    basic_auth = base64.b64encode(credentials).decode("ascii")

    body = urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")

    request = Request(
        SPOTIFY_TOKEN_URL,
        data=body,
        headers={
            "Authorization": f"Basic {basic_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        print(f"\nSpotify returned HTTP {error.code}: {details}")
        if "invalid_grant" in details:
            print(
                "\nHint: 'invalid_grant' usually means either:\n"
                "  1. The authorization code expired or was already used once "
                "(generate a fresh one using the link below), OR\n"
                "  2. The Redirect URI did not exactly match the one used in the "
                "authorization URL and saved in your Spotify Developer Dashboard."
            )
        elif "invalid_client" in details:
            print(
                "\nHint: Check that SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET "
                "in your .env file are correct and have no extra spaces or quotes."
            )
        sys.exit(1)
    except URLError as error:
        print(f"\nCould not reach Spotify: {error}")
        sys.exit(1)


def main() -> None:
    load_dotenv()

    client_id = (os.getenv("SPOTIFY_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("SPOTIFY_CLIENT_SECRET") or "").strip()

    if not client_id or not client_secret:
        print(
            "Error: SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET must be set "
            "in the .env file next to this script."
        )
        sys.exit(1)

    default_redirect = "http://localhost:3000/callback"
    redirect_uri = (
        input(
            f"Enter the EXACT Redirect URI from your Spotify app "
            f"[{default_redirect}]: "
        ).strip()
        or default_redirect
    )

    auth_link = (
        f"{SPOTIFY_AUTH_URL}?"
        + urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": SCOPES,
            }
        )
    )
    print(
        "\nIf your previous code expired or fails, open this link in your "
        "browser and click Agree to get a fresh one:\n"
        f"  {auth_link}\n"
    )

    raw_code = input(
        "Paste either the full callback URL or just the 'code' value: "
    ).strip()
    code = extract_code(raw_code)
    if not code:
        print("Error: no authorization code was entered.")
        sys.exit(1)

    tokens = exchange_code(client_id, client_secret, code, redirect_uri)
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        print("Error: Spotify did not return a refresh_token.")
        sys.exit(1)

    print("\nSuccess! Add this line to your .env file and restart the bot:\n")
    print(f"SPOTIFY_REFRESH_TOKEN={refresh_token}")


if __name__ == "__main__":
    main()
