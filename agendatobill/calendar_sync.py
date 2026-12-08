"""Read iCloud events through CalDAV and define the calendar sync window."""

from datetime import datetime, timedelta, timezone

import caldav
import recurring_ical_events
from caldav.lib.error import NotFoundError
from dotenv import load_dotenv

from agendatobill.billing import (
    PARIS, CalendarOccurrence, CalendarRead, as_utc, calendar_scope, is_all_day, missing_occurrences, stable_event_key,
)
from agendatobill.paths import env_file
from agendatobill.profiles import profile_env


CALDAV_URL = "https://caldav.icloud.com/"
SYNC_PAST = timedelta(days=120)
SYNC_FUTURE = timedelta(days=62)


class CalendarError(Exception):
    """A calendar operation failed with a message safe to display."""


def icloud_credentials():
    load_dotenv(env_file(), override=True)
    email = (profile_env("ICLOUD_EMAIL") or "").strip()
    password = (profile_env("ICLOUD_PASSWORD") or "").strip()
    return email, password


def sync_window(now):
    """Use the configured Paris start date, or the rolling default window."""
    raw = (profile_env("SYNC_START_DATE") or "").strip()
    if not raw:
        return now - SYNC_PAST, now + SYNC_FUTURE
    try:
        start = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=PARIS)
    except ValueError:
        raise CalendarError("SYNC_START_DATE illisible. Utilise le format AAAA-MM-JJ.") from None
    return start, now + SYNC_FUTURE


def _event_components(resource):
    components = resource.icalendar_instance.walk("VEVENT")
    if not components:
        raise ValueError("Missing calendar event.")
    recurring = any({"RRULE", "RDATE", "RECURRENCE-ID"}.intersection(event) for event in components)
    return components, recurring


def _event_key(event, calendar_id):
    uid = str(event.get("UID", "")).strip()
    original_start = event.decoded("RECURRENCE-ID") if "RECURRENCE-ID" in event else None
    return stable_event_key("icloud", calendar_id, uid, original_start)


def _timed_event(event, calendar_id, scope, *, fallback_title=""):
    title = str(event.get("SUMMARY", "")).strip() or fallback_title
    if not title or event.get("STATUS") == "CANCELLED":
        return None
    start, end = event.start, event.end
    if is_all_day(start, end):
        return None
    return CalendarOccurrence(
        _event_key(event, calendar_id), as_utc(start), as_utc(end), title, scope, str(event["UID"]).strip(),
    )


def _occurrences(resource, calendar_id, scope, window_start, window_end):
    # Read the intact recurrence set. Server-side expansion may omit RECURRENCE-ID
    # for the first occurrence, and client expansion needs detached exceptions.
    components, recurring = _event_components(resource)
    if recurring:
        components = recurring_ical_events.of(resource.icalendar_instance).between(window_start, window_end)
    for event in components:
        if recurring and "RECURRENCE-ID" not in event:
            raise ValueError("Missing original start for a recurring event.")
        occurrence = _timed_event(event, calendar_id, scope)
        if occurrence and occurrence.end > window_start and occurrence.start < window_end:
            yield occurrence


def _lookup_occurrence(calendar, calendar_id, previous):
    """Distinguish a deleted occurrence from one moved outside the date query."""
    try:
        resource = calendar.get_event_by_uid(previous.remote_id)
    except NotFoundError:
        return None, True
    original_components, recurring = _event_components(resource)
    components = original_components
    if recurring:
        # A detached exception can have moved outside the previous slot entirely.
        match = next((
            event for event in original_components
            if "RECURRENCE-ID" in event and _event_key(event, calendar_id) == previous.key
        ), None)
        if match is None:
            components = recurring_ical_events.of(resource.icalendar_instance).between(previous.start, previous.end)
    else:
        match = None
    if match is None:
        match = next((event for event in components if _event_key(event, calendar_id) == previous.key), None)
    if match is not None:
        if match.get("STATUS") == "CANCELLED":
            return None, True
        return _timed_event(match, calendar_id, previous.calendar_scope, fallback_title=previous.title), False
    # A bounded expansion alone cannot prove that a recurring occurrence was removed.
    for event in original_components:
        if "RECURRENCE-ID" in event or str(event.get("UID", "")).strip() != previous.remote_id:
            continue
        if event.get("STATUS") == "CANCELLED":
            return None, True
        values = event.get("EXDATE", [])
        if not isinstance(values, list):
            values = [values]
        for value in values:
            if any(
                stable_event_key("icloud", calendar_id, previous.remote_id, excluded.dt) == previous.key
                for excluded in value.dts
            ):
                return None, True
    return None, False


def fetch_icloud_events(email, password, window_start, window_end, *, tracked=()):
    """Return timed occurrences and notices, without changing stored data."""
    occurrences = []
    skipped = 0
    failed = 0
    cancelled = set()
    try:
        with caldav.DAVClient(url=CALDAV_URL, username=email, password=password, timeout=15) as client:
            calendars = list(client.principal().calendars())
            readable = []
            for calendar in calendars:
                try:
                    calendar_id = str(calendar.url or "").rstrip("/")
                    scope = calendar_scope("icloud", calendar_id)
                    events = list(calendar.search(start=window_start, end=window_end, event=True, expand=False))
                except Exception:
                    failed += 1
                    continue
                readable.append((calendar, calendar_id, scope))
                for event in events:
                    try:
                        occurrences.extend(_occurrences(event, calendar_id, scope, window_start, window_end))
                    except Exception:
                        skipped += 1
            if not (failed or skipped):
                seen = {event.key for event in occurrences}
                for calendar, calendar_id, scope in readable:
                    for previous in missing_occurrences(tracked, seen, scope, window_start):
                        try:
                            event, removed = _lookup_occurrence(calendar, calendar_id, previous)
                            if event:
                                occurrences.append(event)
                            if removed:
                                cancelled.add(previous.key)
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
    return CalendarRead(occurrences, notices, cancelled)
