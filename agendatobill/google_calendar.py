"""Google Calendar OAuth and read-only API calls."""

import time
from datetime import date, datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from flask import current_app

from agendatobill import google_oauth
from agendatobill.billing import CalendarOccurrence, CalendarRead, as_utc, calendar_scope, missing_occurrences, stable_event_key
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
    page_tokens = set()
    while True:
        response = google_oauth.request_json(
            "GET", API_URL + path,
            failure="Impossible de lire Google Agenda. Vérifie l’accès au calendrier ou reconnecte Google Agenda.",
            headers={"Authorization": f"Bearer {credentials['access_token']}"},
            params=params,
        )
        items = response.get("items", [])
        if not isinstance(items, list):
            raise CalendarError("La liste reçue de Google Agenda est illisible.")
        yield from items
        page_token = response.get("nextPageToken")
        if not page_token:
            return
        if not isinstance(page_token, str) or page_token in page_tokens:
            raise CalendarError("La lecture des pages Google Agenda est incomplète.")
        page_tokens.add(page_token)
        params["pageToken"] = page_token


def list_calendars(credentials):
    calendars = [
        {"id": item["id"], "name": item.get("summaryOverride") or item.get("summary") or item["id"]}
        for item in _items("/users/me/calendarList", credentials, {"minAccessRole": "reader"})
        if item.get("id")
    ]
    return sorted(calendars, key=lambda calendar: calendar["name"].casefold())


def _event_time(value):
    timestamp = datetime.fromisoformat(value["dateTime"])
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return as_utc(timestamp)


def _timed_event(item, calendar_id, scope, *, fallback_title=""):
    title = (item.get("summary") or "").strip() or fallback_title
    if item.get("status") == "cancelled" or not title:
        return None
    start, end = item["start"], item["end"]
    if start.get("date") and end.get("date"):
        return None
    start, end = _event_time(start), _event_time(end)
    recurring_id = item.get("recurringEventId")
    original_start = None
    if recurring_id:
        original = item["originalStartTime"]
        original_start = _event_time(original) if original.get("dateTime") else date.fromisoformat(original["date"])
    key = stable_event_key("google", calendar_id, recurring_id or item["id"], original_start)
    return CalendarOccurrence(key, start, end, title, scope, item["id"])


def fetch_events(credentials, window_start, window_end, *, tracked=()):
    """Read the selected calendar and explicitly check missing issued lessons."""
    calendar_id = credentials["calendar_id"]
    scope = calendar_scope("google", calendar_id)
    path = "/calendars/" + quote(calendar_id, safe="") + "/events"
    events = []
    cancelled = set()
    skipped = 0
    for item in _items(path, credentials, {
        "timeMin": as_utc(window_start).isoformat(),
        "timeMax": as_utc(window_end).isoformat(),
        "singleEvents": "true",
        "showDeleted": "false",
        "orderBy": "startTime",
        "maxResults": 250,
    }):
        try:
            event = _timed_event(item, calendar_id, scope)
            if event:
                events.append(event)
        except (AttributeError, KeyError, ValueError, TypeError):
            skipped += 1
    if not skipped:
        seen = {event.key for event in events}
        for previous in missing_occurrences(tracked, seen, scope, window_start):
            item = google_oauth.request_json(
                "GET", API_URL + path + "/" + quote(previous.remote_id, safe=""),
                failure="Impossible de vérifier les cours facturés dans Google Agenda.",
                headers={"Authorization": f"Bearer {credentials['access_token']}"}, allow_missing=True,
            )
            if item is None or item.get("status") == "cancelled":
                cancelled.add(previous.key)
                continue
            try:
                event = _timed_event(item, calendar_id, scope, fallback_title=previous.title)
                if event:
                    if event.key != previous.key:
                        raise ValueError("The provider returned a different occurrence.")
                    events.append(event)
            except (AttributeError, KeyError, ValueError, TypeError):
                skipped += 1
    return CalendarRead(events, [f"{skipped} événement(s) Google Agenda illisible(s)."] if skipped else [], cancelled)
