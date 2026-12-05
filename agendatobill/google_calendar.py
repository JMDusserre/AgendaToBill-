"""Google Calendar OAuth and read-only API calls."""

import time
from datetime import datetime
from urllib.parse import quote

from flask import current_app

from agendatobill import google_oauth
from agendatobill.billing import as_utc
from agendatobill.calendar_sync import CalendarError


SCOPES = (
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
)
API_URL = "https://www.googleapis.com/calendar/v3"


def configured():
    return google_oauth.oauth_configured(current_app.config["GOOGLE_REDIRECT_URI"])


def authorization_url(state, verifier):
    if not configured():
        raise CalendarError("La connexion Google Agenda reste à configurer dans .env.")
    return google_oauth.authorization_url(
        current_app.config["GOOGLE_REDIRECT_URI"], SCOPES, state, verifier,
        access_type="offline", prompt="consent",
    )


def _token_request(**grant):
    if not configured():
        raise CalendarError("La connexion Google Agenda reste à configurer dans .env.")
    response = google_oauth.token_response(
        failure="L’autorisation Google a échoué ou a expiré. Reconnecte Google Agenda.",
        **grant,
    )
    try:
        access_token = response["access_token"]
        lifetime = int(response["expires_in"])
        if not isinstance(access_token, str) or not access_token or lifetime <= 0:
            raise ValueError
        tokens = {"access_token": access_token, "expires_at": int(time.time()) + lifetime}
        refresh_token = response.get("refresh_token")
        if isinstance(refresh_token, str) and refresh_token:
            tokens["refresh_token"] = refresh_token
        return tokens
    except (KeyError, TypeError, ValueError):
        raise CalendarError("Google n’a pas fourni de jeton utilisable. Reconnecte Google Agenda.") from None


def exchange_code(code, verifier):
    tokens = _token_request(
        grant_type="authorization_code",
        code=code,
        code_verifier=verifier,
        redirect_uri=current_app.config["GOOGLE_REDIRECT_URI"],
    )
    if not tokens.get("refresh_token"):
        raise CalendarError("Google n’a pas autorisé la synchronisation durable. Reconnecte Google Agenda.")
    return tokens


def _items(path, credentials, params=None):
    if credentials["expires_at"] <= time.time() + 60:
        credentials.update(_token_request(
            grant_type="refresh_token", refresh_token=credentials["refresh_token"],
        ))
    params = dict(params or {})
    while True:
        response = google_oauth.request_json(
            "GET", API_URL + path,
            failure="Impossible de lire Google Agenda. Vérifie l’accès au calendrier ou reconnecte Google Agenda.",
            headers={"Authorization": f"Bearer {credentials['access_token']}"},
            params=params,
        )
        yield from response.get("items", [])
        page_token = response.get("nextPageToken")
        if not page_token:
            return
        params["pageToken"] = page_token


def list_calendars(credentials):
    calendars = [
        {"id": item["id"], "name": item.get("summaryOverride") or item.get("summary") or item["id"]}
        for item in _items("/users/me/calendarList", credentials, {"minAccessRole": "reader"})
        if item.get("id")
    ]
    return sorted(calendars, key=lambda calendar: calendar["name"].casefold())


def fetch_events(credentials, window_start, window_end):
    """Return timed, non-cancelled occurrences from the selected calendar."""
    path = "/calendars/" + quote(credentials["calendar_id"], safe="") + "/events"
    events = []
    skipped = 0
    for item in _items(path, credentials, {
        "timeMin": as_utc(window_start).isoformat(),
        "timeMax": as_utc(window_end).isoformat(),
        "singleEvents": "true",
        "showDeleted": "false",
        "orderBy": "startTime",
        "maxResults": 250,
    }):
        title = item.get("summary", "").strip()
        if item.get("status") == "cancelled" or not title:
            continue
        try:
            start = item.get("start", {}).get("dateTime")
            end = item.get("end", {}).get("dateTime")
            if start and end:
                events.append((datetime.fromisoformat(start), datetime.fromisoformat(end), title))
        except (ValueError, TypeError):
            skipped += 1
    if skipped and not events:
        raise CalendarError("Les événements renvoyés par Google Agenda sont illisibles.")
    return events, [f"{skipped} événement(s) illisible(s) ignoré(s)."] if skipped else []
