"""SQLAlchemy models and helpers for reading and writing the shared cache."""

import json
from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import select, update

db = SQLAlchemy()

RAW_EVENTS_KEY = "raw_events"
AGENDA_EVENTS_KEY = "agenda_events"
BILLING_SNAPSHOT_KEY = "billing_snapshot"


class WorkspaceOwner(db.Model):
    """Prevent two workspaces from claiming the same database."""

    __tablename__ = "workspace_owner"

    id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    workspace = db.Column(db.String(32), nullable=False)


class Student(db.Model):
    __tablename__ = "student"

    nom = db.Column(db.String(200), primary_key=True)
    tarif = db.Column(db.Float, nullable=False)
    parent = db.Column(db.String(200), nullable=False, default="")
    adresse = db.Column(db.String(500), nullable=False, default="")


class EventClientAssignment(db.Model):
    """Keep a manual client choice for one occurrence, even if the client is removed."""

    __tablename__ = "event_client_assignment"

    event_key = db.Column(db.String(500), primary_key=True)
    student_name = db.Column(db.String(200), nullable=True, index=True)


class InvoicedEvent(db.Model):
    """Track billed lessons by event key, including records from legacy imports."""

    __tablename__ = "invoiced_event"

    event_key = db.Column(db.String(500), primary_key=True)


class LegacyInvoiceMatch(db.Model):
    """Preserve historical keys while remembering confirmed and disputed matches."""

    __tablename__ = "legacy_invoice_match"

    event_key = db.Column(db.String(500), primary_key=True)
    legacy_key = db.Column(db.String(500), nullable=False, index=True)
    confirmed = db.Column(db.Boolean, nullable=False)


class InvoiceDocument(db.Model):
    """Store invoice PDFs and the text summary in the same archive."""

    __tablename__ = "invoice_document"

    filename = db.Column(db.String(255), primary_key=True)
    content = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    invoice_number = db.Column(db.Integer, unique=True, nullable=True)
    montant = db.Column(db.Float, nullable=True)
    event_key = db.Column(db.String(500), nullable=True)
    # Decimal text preserves billing inputs on both SQLite and PostgreSQL.
    hourly_rate = db.Column(db.Text, nullable=True)
    lesson_duration_seconds = db.Column(db.Text, nullable=True)


class InvoiceReview(db.Model):
    """Record a user's decision about an archived PDF and one stable occurrence."""

    __tablename__ = "invoice_review"

    event_key = db.Column(db.String(500), primary_key=True)
    filename = db.Column(
        db.String(255), db.ForeignKey("invoice_document.filename", ondelete="CASCADE"),
        primary_key=True, index=True,
    )
    linked = db.Column(db.Boolean, nullable=False)


class InvoiceCorrection(db.Model):
    """Keep the original, replacement and any credit together in the archive."""

    __tablename__ = "invoice_correction"

    original_filename = db.Column(db.String(255), db.ForeignKey("invoice_document.filename"), primary_key=True)
    replacement_filename = db.Column(
        db.String(255), db.ForeignKey("invoice_document.filename"), nullable=False, unique=True,
    )
    credit_filename = db.Column(db.String(255), db.ForeignKey("invoice_document.filename"), unique=True)


class IssuedLesson(db.Model):
    """Keep the original invoice fields and last observation separately from the PDF."""

    __tablename__ = "issued_lesson"

    event_key = db.Column(db.String(500), primary_key=True)
    filename = db.Column(db.String(255), db.ForeignKey("invoice_document.filename", ondelete="CASCADE"),
                         nullable=False, index=True)
    original = db.Column(db.Text, nullable=False)
    latest = db.Column(db.Text, nullable=False)
    original_source = db.Column(db.String(12), nullable=False)
    cancelled = db.Column(db.Boolean, nullable=False, default=False)
    # Retain the columns created by the earlier acknowledgement workflow.
    revision = db.Column(db.String(32), nullable=False)
    reviewed = db.Column(db.Boolean, nullable=False, default=False)


class InvoiceCounter(db.Model):
    """Keep the last issued number even when an invoice is deleted."""

    __tablename__ = "invoice_counter"

    id = db.Column(db.Integer, primary_key=True)
    last_number = db.Column(db.Integer, nullable=False)


class CalendarConnection(db.Model):
    """Track the active calendar and the revision used to validate billing forms."""

    __tablename__ = "calendar_connection"

    id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    revision = db.Column(db.String(32), nullable=False)
    provider = db.Column(db.String(16), nullable=True)
    # Kept for migrating databases that stored credentials on the active row.
    credentials = db.Column(db.LargeBinary, nullable=True)


class SavedCalendar(db.Model):
    """Keep one encrypted connection per provider in this single-user instance."""

    __tablename__ = "saved_calendar"

    provider = db.Column(db.String(16), primary_key=True)
    credentials = db.Column(db.LargeBinary, nullable=False)


class CalendarOAuthFlow(db.Model):
    """Keep Google OAuth handshakes and pending grants off the browser."""

    __tablename__ = "calendar_oauth_flow"

    id = db.Column(db.String(64), primary_key=True)
    revision = db.Column(db.String(32), nullable=False)
    expires_at = db.Column(db.Integer, nullable=False)
    phase = db.Column(db.String(16), nullable=False)
    payload = db.Column(db.LargeBinary, nullable=False)


class GoogleSignInFlow(db.Model):
    """Keep the one-time Google sign-in verifier and nonce on the server."""

    __tablename__ = "google_sign_in_flow"

    state = db.Column(db.String(64), primary_key=True)
    expires_at = db.Column(db.Integer, nullable=False)
    payload = db.Column(db.LargeBinary, nullable=False)


class GoogleSignInIdentity(db.Model):
    """Bind the allowlisted Google address to its verified account identifier."""

    __tablename__ = "google_sign_in_identity"

    email = db.Column(db.String(254), primary_key=True)
    subject = db.Column(db.String(255), nullable=False)


class SyncCache(db.Model):
    __tablename__ = "sync_cache"

    key = db.Column(db.String(64), primary_key=True)
    data_text = db.Column(db.Text, nullable=False, default="")


def students_map():
    rows = Student.query.order_by(Student.nom).all()
    return {
        row.nom: {
            "tarif": row.tarif,
            "parent": row.parent or "",
            "adresse": row.adresse or "",
        }
        for row in rows
    }


def reassign_event_clients(old_name, new_name):
    """Update manual choices when a client is renamed or deleted."""
    db.session.execute(
        update(EventClientAssignment)
        .where(EventClientAssignment.student_name == old_name)
        .values(student_name=new_name)
    )


def invoiced_keys():
    return (
        set(db.session.scalars(select(InvoicedEvent.event_key)))
        | set(db.session.scalars(select(InvoiceDocument.event_key).where(InvoiceDocument.event_key.is_not(None))))
        | set(db.session.scalars(select(LegacyInvoiceMatch.event_key).where(LegacyInvoiceMatch.confirmed)))
        | set(db.session.scalars(
            select(InvoiceReview.event_key).join(InvoiceDocument).where(InvoiceReview.linked)
        ))
    )


def lock_calendar_revision(revision):
    """Serialize a write with source changes while the expected revision is active."""
    return db.session.execute(
        update(CalendarConnection)
        .where(CalendarConnection.id == 1, CalendarConnection.revision == revision)
        .values(revision=CalendarConnection.revision)
        .returning(CalendarConnection.id)
    ).scalar_one_or_none() is not None


def cache_text(key):
    row = db.session.get(SyncCache, key)
    if row is None:
        return None
    return row.data_text or ""


def write_cache(key, text):
    row = db.session.get(SyncCache, key)
    if row is None:
        db.session.add(SyncCache(key=key, data_text=text))
    else:
        row.data_text = text


def load_agenda_events():
    raw = cache_text(AGENDA_EVENTS_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def write_sync(raw_lines, agenda_events):
    write_cache(RAW_EVENTS_KEY, "\n".join(raw_lines))
    write_cache(AGENDA_EVENTS_KEY, json.dumps(agenda_events, ensure_ascii=False))


def save_sync(raw_lines, agenda_events):
    """Commit the billing queue and calendar view in the same transaction."""
    write_sync(raw_lines, agenda_events)
    db.session.commit()
