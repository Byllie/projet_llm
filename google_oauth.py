"""OAuth 2.0 Google pour le serveur MCP Agenda (calendarmcp.googleapis.com).

Flow « web » classique :
  1. /google/connect?username=... redirige vers le consentement Google.
  2. Google rappelle /google/callback avec un code.
  3. On échange le code contre un refresh token (stocké en base).
  4. get_access_token() sert (et rafraîchit) les access tokens pour
     appeler le serveur MCP hébergé par Google en Bearer.
"""

import os
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests

from bd import (
    db_connect,
    get_google_token,
    set_google_access_token,
    upsert_google_token,
)

AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.freebusy",
]


class GoogleNotConnected(Exception):
    """L'utilisateur n'a pas encore connecté son agenda Google."""


def _config():
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise GoogleNotConnected(
            "GOOGLE_CLIENT_ID et GOOGLE_CLIENT_SECRET manquent dans la configuration."
        )
    return client_id, client_secret


def redirect_uri():
    base = os.environ.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    return f"{base}/google/callback"


def auth_url(username):
    """URL de consentement Google pour ce chercheur."""
    client_id, _ = _config()
    return (
        AUTH_URI
        + "?"
        + urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": username,
        })
    )


def exchange_code(code, username):
    """Échange le code d'autorisation contre les tokens et les stocke."""
    client_id, client_secret = _config()
    response = requests.post(TOKEN_URI, data={
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
    }, timeout=15)
    if response.status_code != 200:
        raise GoogleNotConnected(f"Google a refusé le code (HTTP {response.status_code}).")
    tokens = response.json()
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise GoogleNotConnected("Google n'a pas renvoyé de refresh token.")
    expires_at = datetime.fromtimestamp(time.time() + int(tokens.get("expires_in", 3600)), tz=timezone.utc)
    conn = db_connect()
    try:
        upsert_google_token(
            conn, username, refresh_token,
            tokens.get("access_token"), expires_at,
        )
    finally:
        conn.close()


def get_access_token(username):
    """Access token valide pour le serveur MCP, avec refresh automatique."""
    conn = db_connect()
    try:
        row = get_google_token(conn, username)
        if not row:
            raise GoogleNotConnected(
                "Agenda Google non connecté : ouvre {}/google/connect?username={}"
                .format(os.environ.get("APP_BASE_URL", "http://localhost:8000"), username)
            )
        refresh_token, access_token, expires_at = row
        # psycopg2 renvoie expires_at en datetime naïf (UTC) ou None.
        if access_token and expires_at and expires_at.timestamp() > time.time() + 60:
            return access_token
    finally:
        conn.close()

    client_id, client_secret = _config()
    response = requests.post(TOKEN_URI, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }, timeout=15)
    if response.status_code != 200:
        raise GoogleNotConnected(
            f"Le refresh du token Google a échoué (HTTP {response.status_code})."
        )
    tokens = response.json()
    expires_at = datetime.fromtimestamp(time.time() + int(tokens.get("expires_in", 3600)), tz=timezone.utc)
    conn = db_connect()
    try:
        set_google_access_token(conn, username, tokens["access_token"], expires_at)
    finally:
        conn.close()
    return tokens["access_token"]
