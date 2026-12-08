"""Store calendar connections and switch both billing and display caches together."""

import base64
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from agendatobill import google_calendar
from agendatobill.billing import (
    CALENDAR_CHANGED,
    STABLE_KEY_PREFIX,
    as_utc,
    event_key,
    event_status,
    starts_before_day,
)
from agendatobill.calendar_sync import CalendarError, fetch_icloud_events, icloud_credentials, sync_window
from agendatobill.google_oauth import GoogleRequestError
from agendatobill.issued_lessons import observe_issued_lessons, tracked_occurrences
from agendatobill.models import (
    BILLING_SNAPSHOT_KEY,
    RAW_EVENTS_KEY,
    CalendarConnection,
    EventClientAssignment,
    InvoiceDocument,
    InvoiceReview,
    LegacyInvoiceMatch,
    SavedCalendar,
    cache_text,
    db,
    invoiced_keys,
    lock_calendar_revision,
    write_cache,
    write_sync,
)
from agendatobill.profiles import profile_env

PROVIDER_LABELS = {"icloud": "Apple iCloud", "google": "Google Agenda"}
STALE_AGENDA = "L’agenda précédent reste consultable. La facturation est bloquée jusqu’à une synchronisation complète."
UNAVAILABLE_SNAPSHOT = "unavailable"


@dataclass(frozen=True)
class CalendarSyncResult:
    notices: list[str]
    revision: str | None = None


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


def _read_events(provider, credentials, now, tracked):
    window_start, window_end = sync_window(now)
    if provider == "icloud":
        read = fetch_icloud_events(
            credentials["email"], credentials["password"], window_start, window_end, tracked=tracked,
        )
    else:
        read = google_calendar.fetch_events(credentials, window_start, window_end, tracked=tracked)
    if read.notices:
        raise CalendarError("Lecture partielle de l’agenda. " + " ".join(read.notices))
    occurrences = {}
    for event in read.occurrences:
        title = " ".join(event.title.replace("|", " ").splitlines()).strip()
        if not title or event.end <= event.start:
            continue
        event = replace(event, title=title)
        if event.key in occurrences and occurrences[event.key] != event:
            raise CalendarError("Lecture partielle de l’agenda. Deux événements ont le même identifiant.")
        occurrences[event.key] = event
    if read.cancelled.intersection(occurrences):
        raise CalendarError("Lecture partielle de l’agenda. Un cours est à la fois présent et annulé.")
    return replace(read, occurrences=sorted(occurrences.values(), key=lambda event: (event.start, event.end, event.key)))


def _link_legacy_history(occurrences):
    billed = invoiced_keys()
    legacy_billed = {key for key in billed if not key.startswith(STABLE_KEY_PREFIX)}
    legacy_assignments = {
        row.event_key: row for row in EventClientAssignment.query.all()
        if not row.event_key.startswith(STABLE_KEY_PREFIX)
    }
    matches = {row.event_key: row for row in LegacyInvoiceMatch.query.all()}
    linked_keys = {row.legacy_key for row in matches.values()}
    archive_names = defaultdict(set)
    archive_keys = dict(db.session.execute(
        select(InvoiceDocument.filename, InvoiceDocument.event_key).where(
            InvoiceDocument.event_key.is_not(None), func.lower(InvoiceDocument.filename).endswith(".pdf"),
        )
    ).tuples().all())
    for filename, legacy in archive_keys.items():
        if legacy in legacy_billed:
            archive_names[legacy].add(filename)
    dismissed = defaultdict(set)
    manual = set()
    for review in InvoiceReview.query.all():
        legacy = archive_keys.get(review.filename)
        if review.linked:
            linked_keys.add(legacy)
            manual.add(review.event_key)
        else:
            dismissed[review.event_key].add(review.filename)
    candidates = defaultdict(set)
    for event in occurrences:
        legacy = event_key(event.start, event.end, event.title)
        if legacy in legacy_billed or legacy in legacy_assignments:
            candidates[legacy].add(event.key)

    for legacy, keys in candidates.items():
        if legacy in legacy_billed:
            # Remember conflicts so a later move or deletion cannot silently resolve them.
            confirmed = (
                len(keys) == 1 and len(archive_names[legacy]) <= 1
                and legacy not in linked_keys and not keys.intersection(billed)
            )
            for key in keys - matches.keys() - manual:
                if archive_names[legacy] and archive_names[legacy] <= dismissed[key]:
                    continue
                db.session.add(LegacyInvoiceMatch(event_key=key, legacy_key=legacy, confirmed=confirmed))
                if confirmed:
                    billed.add(key)
        if len(keys) == 1 and legacy in legacy_assignments:
            key = next(iter(keys))
            if db.session.get(EventClientAssignment, key) is None:
                legacy_assignments[legacy].event_key = key
    return billed


def _write_snapshot(read, now):
    window_start, window_end = sync_window(now)
    limit_day = window_start.date() if (profile_env("SYNC_START_DATE") or "").strip() else None
    occurrences = [
        event for event in read.occurrences
        if as_utc(event.start) < as_utc(window_end) and as_utc(event.end) > as_utc(window_start)
        and not starts_before_day(event.start, limit_day)
    ]
    billed = _link_legacy_history(occurrences)
    observe_issued_lessons(read)
    raw_lines = []
    agenda_events = []
    completed = []
    for event in occurrences:
        status = event_status(event.start, event.end, now)
        if status == "terminé":
            line = event.cache_line()
            completed.append(line)
            if event.key not in billed:
                raw_lines.append(line)
        agenda_events.append({
            "iso_start": event.start.isoformat(), "summary": event.title, "status": status, "event_key": event.key,
        })
    write_sync(raw_lines, agenda_events)
    # Issuing a PDF changes the billing queue, but not the agenda the form was based on.
    signature = hashlib.sha256("\n".join(completed).encode()).hexdigest()
    changed = signature != cache_text(BILLING_SNAPSHOT_KEY)
    write_cache(BILLING_SNAPSHOT_KEY, signature)
    return changed


def activate_calendar(provider, credentials, revision):
    """Validate the candidate before atomically replacing the active calendar."""
    _cipher()
    now = datetime.now(timezone.utc)
    read = _read_events(provider, credentials, now, tracked_occurrences())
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
    _write_snapshot(read, now)
    db.session.commit()
    return []


def sync_active_calendar():
    connection = current_connection()
    provider = active_provider(connection)
    if not provider:
        return CalendarSyncResult([])
    revision = connection.revision
    try:
        credentials = saved_credentials(provider)
        original = credentials.copy()
        now = datetime.now(timezone.utc)
        tracked = tracked_occurrences()
        db.session.rollback()
        read = _read_events(provider, credentials, now, tracked)
        if not lock_calendar_revision(revision):
            db.session.rollback()
            return CalendarSyncResult([CALENDAR_CHANGED])
        saved = db.session.get(SavedCalendar, provider, populate_existing=True)
        if saved is not None and decrypt_credentials(saved.credentials) != original:
            # A concurrent sync already refreshed these tokens and saved its snapshot.
            db.session.rollback()
            return CalendarSyncResult([CALENDAR_CHANGED])
        if saved is not None and credentials != original:
            saved.credentials = encrypt_credentials(credentials)
        changed = _write_snapshot(read, now)
        if changed:
            revision = uuid4().hex
            current_connection().revision = revision
        db.session.commit()
        return CalendarSyncResult([], revision)
    except (CalendarError, GoogleRequestError) as exc:
        return _invalidate_billing_snapshot(revision, str(exc))
    except SQLAlchemyError:
        return _invalidate_billing_snapshot(revision, "La synchronisation n’a pas pu être enregistrée.")


def _invalidate_billing_snapshot(revision, notice):
    db.session.rollback()
    try:
        if lock_calendar_revision(revision) and cache_text(BILLING_SNAPSHOT_KEY) != UNAVAILABLE_SNAPSHOT:
            current_connection().revision = uuid4().hex
            write_cache(RAW_EVENTS_KEY, "")
            write_cache(BILLING_SNAPSHOT_KEY, UNAVAILABLE_SNAPSHOT)
            db.session.commit()
        else:
            db.session.rollback()
    except SQLAlchemyError:
        db.session.rollback()
    return CalendarSyncResult([notice, STALE_AGENDA])
