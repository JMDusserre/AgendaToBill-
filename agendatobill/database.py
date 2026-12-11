"""Resolve database configuration and initialize current and legacy storage."""

import json
import os
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import inspect, text

from agendatobill.models import (
    AGENDA_EVENTS_KEY,
    RAW_EVENTS_KEY,
    InvoiceCounter,
    InvoiceDocument,
    InvoicedEvent,
    Student,
    SyncCache,
    WorkspaceOwner,
    db,
)
from agendatobill.paths import data_file, invoice_dir


def database_uri(override=None):
    """Select the configured database or fall back to the local SQLite file."""
    forced = (os.environ.get("AGENDA_DATABASE_URL") or "").strip()
    url = override or forced or (os.environ.get("DATABASE_URL") or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql+psycopg://"):
        url = "postgresql+psycopg2://" + url[len("postgresql+psycopg://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    if url:
        return url
    return "sqlite:///" + data_file("local.db").as_posix()


def ensure_invoice_columns():
    """Add invoice metadata columns to databases created by older releases."""
    inspector = inspect(db.engine)
    if "invoice_document" not in inspector.get_table_names():
        return
    names = {column["name"] for column in inspector.get_columns("invoice_document")}
    amount_type = "DOUBLE PRECISION" if db.engine.dialect.name == "postgresql" else "FLOAT"
    with db.engine.begin() as connection:
        if "invoice_number" not in names:
            connection.execute(text("ALTER TABLE invoice_document ADD COLUMN invoice_number INTEGER"))
        if "montant" not in names:
            connection.execute(text(f"ALTER TABLE invoice_document ADD COLUMN montant {amount_type}"))
        if "event_key" not in names:
            connection.execute(text("ALTER TABLE invoice_document ADD COLUMN event_key VARCHAR(500)"))
        # PostgreSQL workers can start concurrently during a deployment.
        if_not_exists = "IF NOT EXISTS " if db.engine.dialect.name == "postgresql" else ""
        for column in ("hourly_rate", "lesson_duration_seconds"):
            if column not in names:
                connection.execute(text(f"ALTER TABLE invoice_document ADD COLUMN {if_not_exists}{column} TEXT"))
        connection.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_invoice_document_invoice_number "
            "ON invoice_document (invoice_number)"
        ))


def import_legacy_files():
    """Seed empty tables from the files used before database storage."""

    if Student.query.count() == 0:
        path = data_file("students.json")
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
            if isinstance(data, dict):
                for nom, info in data.items():
                    if not isinstance(info, dict) or "tarif" not in info:
                        continue
                    nom = str(nom).strip().lower()
                    if not nom or db.session.get(Student, nom) is not None:
                        continue
                    db.session.add(Student(
                        nom=nom,
                        tarif=float(info["tarif"]),
                        parent=(info.get("parent") or ""),
                        adresse=(info.get("adresse") or ""),
                    ))

    if db.session.query(InvoicedEvent).count() == 0:
        path = data_file("invoiced.json")
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = []
            if isinstance(data, list):
                seen = set()
                for key in data:
                    key = str(key or "").strip()
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    db.session.add(InvoicedEvent(event_key=key))

    if db.session.get(SyncCache, RAW_EVENTS_KEY) is None:
        raw_path = data_file("raw_events.txt")
        agenda_path = data_file("agenda.json")
        if raw_path.is_file():
            db.session.add(SyncCache(key=RAW_EVENTS_KEY, data_text=raw_path.read_text(encoding="utf-8")))
        if agenda_path.is_file():
            db.session.add(SyncCache(key=AGENDA_EVENTS_KEY, data_text=agenda_path.read_text(encoding="utf-8")))

    # Once the counter exists, an empty archive may be the result of deletions.
    if InvoiceDocument.query.count() == 0 and db.session.get(InvoiceCounter, 1) is None:
        folder = invoice_dir()
        if folder.is_dir():
            for path in folder.iterdir():
                if not path.is_file() or path.suffix.lower() not in {".pdf", ".txt"}:
                    continue
                modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                db.session.add(InvoiceDocument(
                    filename=path.name,
                    content=path.read_bytes(),
                    created_at=modified,
                ))

    db.session.commit()


def claim_workspace_database(workspace):
    """Bind the physical database before importing or writing workspace data."""
    with db.engine.begin() as connection:
        WorkspaceOwner.__table__.create(connection, checkfirst=True)
        connection.execute(text(
            "INSERT INTO workspace_owner (id, workspace) VALUES (1, :workspace) "
            "ON CONFLICT (id) DO NOTHING"
        ), {"workspace": workspace})
        actual = connection.execute(text("SELECT workspace FROM workspace_owner WHERE id = 1")).scalar_one()
        if actual != workspace:
            raise ValueError("This database already belongs to a different workspace.")


def initialize_database(*, workspace=None, import_legacy=True):
    """Prepare storage at startup inside the Flask application context."""
    if workspace:
        claim_workspace_database(workspace)
    db.create_all()
    ensure_invoice_columns()
    if import_legacy:
        import_legacy_files()
    db.session.execute(text(
        "INSERT INTO calendar_connection (id, revision) VALUES (1, :revision) "
        "ON CONFLICT (id) DO NOTHING"
    ), {"revision": uuid4().hex})
    # Move the existing ciphertext without requiring the encryption key at startup.
    db.session.execute(text(
        "INSERT INTO saved_calendar (provider, credentials) "
        "SELECT provider, credentials FROM calendar_connection "
        "WHERE id = 1 AND provider IN ('icloud', 'google') AND credentials IS NOT NULL "
        "ON CONFLICT (provider) DO NOTHING"
    ))
    db.session.execute(text(
        "UPDATE calendar_connection SET credentials = NULL "
        "WHERE id = 1 AND provider IN ('icloud', 'google') AND credentials IS NOT NULL"
    ))
    db.session.commit()
