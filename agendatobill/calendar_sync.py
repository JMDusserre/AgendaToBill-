"""Read iCloud events and update the database cache used by the web pages."""

import os
from datetime import datetime, timedelta, timezone

import caldav
from dotenv import load_dotenv

from agendatobill.billing import (
    PARIS,
    as_utc,
    event_key,
    event_status,
    expand_occurrences,
    is_all_day,
    should_keep_previous_events,
    starts_before_day,
)
from agendatobill.models import RAW_EVENTS_KEY, cache_text, db, invoiced_keys, save_sync
from agendatobill.paths import env_file


CALDAV_URL = "https://caldav.icloud.com/"
SYNC_PAST = timedelta(days=120)
SYNC_FUTURE = timedelta(days=62)


def icloud_credentials():
    load_dotenv(env_file(), override=True)
    email = (os.environ.get("ICLOUD_EMAIL") or "").strip()
    password = (os.environ.get("ICLOUD_PASSWORD") or "").strip()
    return email, password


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


def sync_start_date():
    """Return the configured Paris date, None when unset, or False when invalid."""
    raw = (os.environ.get("SYNC_START_DATE") or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return False


def fetch_icloud_events():
    """Update both calendar caches and return a user-visible notice when needed."""
    email, password = icloud_credentials()
    if not email or not password:
        return "Identifiants iCloud manquants. Les cours déjà enregistrés n'ont pas été modifiés."
    start_limit = sync_start_date()
    if start_limit is False:
        return "SYNC_START_DATE illisible. Utilise le format AAAA-MM-JJ. Les cours déjà enregistrés n'ont pas été modifiés."
    try:
        client = caldav.DAVClient(url=CALDAV_URL, username=email, password=password)
        principal = client.principal()
        raw_lines = []
        agenda_events = []
        already_invoiced = invoiced_keys()
        skipped = 0
        failed_calendars = 0
        seen_calendars = 0
        now = datetime.now(timezone.utc)
        if start_limit:
            window_start = datetime(start_limit.year, start_limit.month, start_limit.day, tzinfo=PARIS)
        else:
            window_start = now - SYNC_PAST
        window_end = now + SYNC_FUTURE

        for calendar in principal.calendars():
            seen_calendars += 1
            try:
                events = calendar_events(calendar, window_start, window_end)
            except Exception:
                failed_calendars += 1
                continue
            for event in events:
                try:
                    vevent = event.vobject_instance.vevent
                    summary = str(vevent.summary.value) if hasattr(vevent, "summary") else ""
                    summary = summary.replace("|", " ").strip()
                    if not summary:
                        continue
                    dtstart = vevent.dtstart.value
                    dtend = vevent.dtend.value if hasattr(vevent, "dtend") else dtstart
                    if is_all_day(dtstart, dtend):
                        continue
                    instances = expand_occurrences(
                        dtstart,
                        dtend,
                        rrule_text(vevent),
                        exdates_of(vevent),
                        window_start,
                        window_end,
                    )
                    for start, end in instances:
                        if start_limit and starts_before_day(start, start_limit):
                            continue
                        status = event_status(start, end, now)
                        start_utc = as_utc(start)
                        end_utc = as_utc(end)
                        # The billing preview only needs completed, unbilled events.
                        if status == "terminé" and event_key(start, end, summary) not in already_invoiced:
                            raw_lines.append(f"{start_utc.isoformat()}|{end_utc.isoformat()}|{summary}")
                        agenda_events.append({
                            "iso_start": start_utc.isoformat(),
                            "summary": summary,
                            "status": status,
                        })
                except Exception:
                    skipped += 1

        if seen_calendars and failed_calendars == seen_calendars:
            return "Aucun calendrier n'a pu être lu. Les cours déjà enregistrés n'ont pas été modifiés."
        # Preserve the last billing snapshot when the new agenda is entirely empty.
        previous_raw = cache_text(RAW_EVENTS_KEY) or ""
        if should_keep_previous_events(len(agenda_events), previous_raw):
            return "La synchro n'a renvoyé aucun événement. Les événements déjà enregistrés ont été conservés."

        save_sync(raw_lines, agenda_events)
        notes = []
        if failed_calendars:
            notes.append(f"{failed_calendars} calendrier(s) illisible(s) ignoré(s).")
        if skipped:
            notes.append(f"{skipped} événement(s) illisible(s) ignoré(s).")
        return " ".join(notes) or None
    except Exception as exc:
        db.session.rollback()
        return f"Synchro iCloud impossible : {exc}. Les cours déjà enregistrés n'ont pas été modifiés."
