"""Read iCloud events through CalDAV and define the calendar sync window."""

import os
from datetime import datetime, timedelta, timezone

import caldav
import recurring_ical_events
from dotenv import load_dotenv

from agendatobill.billing import CalendarOccurrence, PARIS, as_utc, is_all_day, stable_event_key
from agendatobill.paths import env_file


CALDAV_URL = "https://caldav.icloud.com/"
SYNC_PAST = timedelta(days=120)
SYNC_FUTURE = timedelta(days=62)


class CalendarError(Exception):
    """A calendar operation failed with a message safe to display."""


def icloud_credentials():
    load_dotenv(env_file(), override=True)
    email = (os.environ.get("ICLOUD_EMAIL") or "").strip()
    password = (os.environ.get("ICLOUD_PASSWORD") or "").strip()
    return email, password


def sync_window(now):
    """Use the configured Paris start date, or the rolling default window."""
    raw = (os.environ.get("SYNC_START_DATE") or "").strip()
    if not raw:
        return now - SYNC_PAST, now + SYNC_FUTURE
    try:
        start = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=PARIS)
    except ValueError:
        raise CalendarError("SYNC_START_DATE illisible. Utilise le format AAAA-MM-JJ.") from None
    return start, now + SYNC_FUTURE


def _occurrences(resource, calendar_id, window_start, window_end):
    # Read the intact recurrence set. Server-side expansion may omit RECURRENCE-ID
    # for the first occurrence, and client expansion needs detached exceptions.
    calendar = resource.icalendar_instance
    components = calendar.walk("VEVENT")
    if not components:
        raise ValueError("Missing calendar event.")
    recurring = any({"RRULE", "RDATE", "RECURRENCE-ID"}.intersection(event) for event in components)
    if recurring:
        components = recurring_ical_events.of(calendar).between(window_start, window_end)
    for event in components:
        title = str(event.get("SUMMARY", "")).strip()
        if not title or event.get("STATUS") == "CANCELLED":
            continue
        start, end = event.start, event.end
        if is_all_day(start, end):
            continue
        start, end = as_utc(start), as_utc(end)
        if end <= start or end <= window_start or start >= window_end:
            continue
        original_start = event.decoded("RECURRENCE-ID") if recurring else None
        key = stable_event_key("icloud", calendar_id, str(event.get("UID", "")).strip(), original_start)
        yield CalendarOccurrence(key, start, end, title)


def fetch_icloud_events(email, password, window_start, window_end):
    """Return timed occurrences and notices, without changing stored data."""
    occurrences = []
    skipped = 0
    failed = 0
    try:
        with caldav.DAVClient(url=CALDAV_URL, username=email, password=password, timeout=15) as client:
            calendars = list(client.principal().calendars())
            for calendar in calendars:
                try:
                    calendar_id = str(calendar.url or "").rstrip("/")
                    events = list(calendar.search(start=window_start, end=window_end, event=True, expand=False))
                except Exception:
                    failed += 1
                    continue
                for event in events:
                    try:
                        occurrences.extend(_occurrences(event, calendar_id, window_start, window_end))
                    except Exception:
                        skipped += 1
    except Exception:
        raise CalendarError("Connexion iCloud impossible. Vérifie le compte et le mot de passe pour application.") from None

    if failed and failed == len(calendars):
        raise CalendarError("Aucun calendrier iCloud n’a pu être lu.")
    notices = []
    if failed:
        notices.append(f"{failed} calendrier(s) iCloud illisible(s).")
    if skipped:
        notices.append(f"{skipped} événement(s) iCloud illisible(s).")
    return occurrences, notices
