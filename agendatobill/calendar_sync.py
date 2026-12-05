"""Read iCloud events through CalDAV and define the calendar sync window."""

import os
from datetime import datetime, timedelta, timezone

import caldav
from dotenv import load_dotenv

from agendatobill.billing import PARIS, expand_occurrences, is_all_day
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


def rrule_text(vevent):
    if not hasattr(vevent, "rrule"):
        return None
    value = vevent.rrule.value
    return value if isinstance(value, str) else str(value)


def exdates_of(vevent):
    if not hasattr(vevent, "exdate"):
        return []
    value = vevent.exdate.value
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, datetime)]


def calendar_events(calendar, window_start, window_end):
    """Request expanded events when the calendar client supports that option."""
    try:
        return calendar.search(start=window_start, end=window_end, event=True, expand=True)
    except TypeError:
        return calendar.search(start=window_start, end=window_end, event=True)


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
                    events = calendar_events(calendar, window_start, window_end)
                except Exception:
                    failed += 1
                    continue
                for event in events:
                    try:
                        vevent = event.vobject_instance.vevent
                        summary = str(vevent.summary.value).strip() if hasattr(vevent, "summary") else ""
                        if not summary:
                            continue
                        start = vevent.dtstart.value
                        end = vevent.dtend.value if hasattr(vevent, "dtend") else start
                        if is_all_day(start, end):
                            continue
                        instances = expand_occurrences(
                            start, end, rrule_text(vevent), exdates_of(vevent), window_start, window_end,
                        )
                        occurrences.extend((start, end, summary) for start, end in instances)
                    except Exception:
                        skipped += 1
    except Exception:
        raise CalendarError("Connexion iCloud impossible. Vérifie le compte et le mot de passe pour application.") from None

    if not calendars or failed == len(calendars):
        raise CalendarError("Aucun calendrier iCloud n’a pu être lu.")
    if not occurrences and (skipped or failed):
        raise CalendarError("La lecture des événements iCloud a échoué.")
    notices = []
    if failed:
        notices.append(f"{failed} calendrier(s) illisible(s) ignoré(s).")
    if skipped:
        notices.append(f"{skipped} événement(s) illisible(s) ignoré(s).")
    return occurrences, notices
