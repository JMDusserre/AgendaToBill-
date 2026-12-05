"""Store calendar connections and switch both billing and display caches together."""

import base64
import hashlib
import json
import os
from datetime import datetime, timezone
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from agendatobill import google_calendar
from agendatobill.billing import (
    CALENDAR_CHANGED,
    as_utc,
    event_key,
    event_status,
    should_keep_previous_events,
    starts_before_day,
)
from agendatobill.calendar_sync import CalendarError, fetch_icloud_events, icloud_credentials, sync_window
from agendatobill.google_oauth import GoogleRequestError
from agendatobill.models import (
    RAW_EVENTS_KEY,
    CalendarConnection,
    SavedCalendar,
    cache_text,
    db,
    invoiced_keys,
    lock_calendar_revision,
    write_sync,
)

PROVIDER_LABELS = {"icloud": "Apple iCloud", "google": "Google Agenda"}


def current_connection():
    return db.session.get(CalendarConnection, 1)


def active_provider(connection):
    if connection.provider:
        return connection.provider
    return "icloud" if all(icloud_credentials()) else None


def saved_providers():
    providers = set(db.session.scalars(select(SavedCalendar.provider)))
    if "icloud" not in providers and all(icloud_credentials()):
        providers.add("icloud")
    return providers


def secret_storage_ready():
    return bool(current_app.config["CALENDAR_SECRET"])


def _cipher():
    secret = current_app.config["CALENDAR_SECRET"]
    if not secret:
        raise CalendarError("Définis une SECRET_KEY privée et permanente dans .env, puis relance AgendaToBill.")
    key = hashlib.sha256(("agendatobill:calendar:" + secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_credentials(credentials):
    return _cipher().encrypt(json.dumps(credentials).encode())


def decrypt_credentials(payload):
    try:
        return json.loads(_cipher().decrypt(payload))
    except (InvalidToken, TypeError, ValueError):
        raise CalendarError("Les identifiants enregistrés sont illisibles. Reconnecte l’agenda depuis les réglages.") from None


def saved_credentials(provider):
    saved = db.session.get(SavedCalendar, provider)
    if saved is not None:
        return decrypt_credentials(saved.credentials)
    if provider == "icloud":
        email, password = icloud_credentials()
        if email and password:
            return {"email": email, "password": password}
    raise CalendarError(f"Connecte d’abord {PROVIDER_LABELS[provider]} dans les réglages.")


def _read_events(provider, credentials, now):
    window_start, window_end = sync_window(now)
    if provider == "icloud":
        events, notices = fetch_icloud_events(credentials["email"], credentials["password"], window_start, window_end)
    else:
        events, notices = google_calendar.fetch_events(credentials, window_start, window_end)
    if (os.environ.get("SYNC_START_DATE") or "").strip():
        events = [event for event in events if not starts_before_day(event[0], window_start.date())]
    return events, notices


def _write_snapshot(occurrences, now):
    billed = invoiced_keys()
    raw_lines = []
    agenda_events = []
    seen = set()
    for start, end, summary in occurrences:
        # Keep the existing event keys so switching calendars preserves billing history.
        summary = " ".join(summary.replace("|", " ").splitlines()).strip()
        start, end = as_utc(start), as_utc(end)
        if not summary or end <= start:
            continue
        key = event_key(start, end, summary)
        if key in seen:
            continue
        seen.add(key)
        status = event_status(start, end, now)
        if status == "terminé" and key not in billed:
            raw_lines.append(f"{start.isoformat()}|{end.isoformat()}|{summary}")
        agenda_events.append({"iso_start": start.isoformat(), "summary": summary, "status": status})
    write_sync(raw_lines, agenda_events)


def activate_calendar(provider, credentials, revision):
    """Validate the candidate before atomically replacing the active calendar."""
    _cipher()
    now = datetime.now(timezone.utc)
    occurrences, notices = _read_events(provider, credentials, now)
    updated = db.session.execute(
        update(CalendarConnection)
        .where(CalendarConnection.id == 1, CalendarConnection.revision == revision)
        .values(provider=provider, revision=uuid4().hex)
        .returning(CalendarConnection.id)
    ).scalar_one_or_none()
    if updated is None:
        raise CalendarError(CALENDAR_CHANGED)
    saved = db.session.get(SavedCalendar, provider)
    if saved is None:
        saved = SavedCalendar(provider=provider)
        db.session.add(saved)
    saved.credentials = encrypt_credentials(credentials)
    _write_snapshot(occurrences, now)
    db.session.commit()
    return notices


def sync_active_calendar():
    connection = current_connection()
    provider = active_provider(connection)
    if not provider:
        return []
    revision = connection.revision
    try:
        credentials = saved_credentials(provider)
        original = credentials.copy()
        now = datetime.now(timezone.utc)
        occurrences, notices = _read_events(provider, credentials, now)
        if not lock_calendar_revision(revision):
            db.session.rollback()
            return []
        saved = db.session.get(SavedCalendar, provider, populate_existing=True)
        if saved is not None and decrypt_credentials(saved.credentials) != original:
            # A concurrent sync already refreshed these tokens and saved its snapshot.
            db.session.rollback()
            return []
        if saved is not None and credentials != original:
            saved.credentials = encrypt_credentials(credentials)
        if provider == "icloud" and should_keep_previous_events(len(occurrences), cache_text(RAW_EVENTS_KEY)):
            db.session.rollback()
            return ["La synchro n’a renvoyé aucun événement. Les événements déjà enregistrés ont été conservés."]
        _write_snapshot(occurrences, now)
        db.session.commit()
        return notices
    except (CalendarError, GoogleRequestError) as exc:
        db.session.rollback()
        return [f"{exc} Les cours déjà enregistrés ont été conservés."]
    except SQLAlchemyError:
        db.session.rollback()
        return ["La synchronisation n’a pas pu être enregistrée. Les cours déjà enregistrés ont été conservés."]
