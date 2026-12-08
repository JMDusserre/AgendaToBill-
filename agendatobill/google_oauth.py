"""Shared server-side Google OAuth requests."""

import base64
import hashlib
from urllib.parse import urlencode

import requests
from flask import current_app


AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleRequestError(Exception):
    """A Google request failed with a message safe to display."""


def oauth_configured(redirect_uri):
    return bool(redirect_uri and current_app.config["GOOGLE_CLIENT_ID"] and current_app.config["GOOGLE_CLIENT_SECRET"])


def authorization_url(redirect_uri, scopes, state, verifier, **options):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=")
    return AUTHORIZATION_URL + "?" + urlencode({
        "client_id": current_app.config["GOOGLE_CLIENT_ID"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": challenge.decode("ascii"),
        "code_challenge_method": "S256",
        **options,
    })


def request_json(method, url, *, failure, allow_missing=False, **kwargs):
    try:
        response = requests.request(method, url, timeout=15, allow_redirects=False, **kwargs)
        if allow_missing and response.status_code in (404, 410):
            return None
        if response.status_code == 200:
            payload = response.json()
            if isinstance(payload, dict):
                return payload
    except (requests.RequestException, ValueError):
        pass
    raise GoogleRequestError(failure)


def token_response(*, failure, **grant):
    return request_json(
        "POST", TOKEN_URL, failure=failure,
        data={
            "client_id": current_app.config["GOOGLE_CLIENT_ID"],
            "client_secret": current_app.config["GOOGLE_CLIENT_SECRET"],
            **grant,
        },
    )
