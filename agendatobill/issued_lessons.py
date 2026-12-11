"""Track calendar changes to lessons whose invoices are already archived."""

import json
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select

from agendatobill.billing import STABLE_KEY_PREFIX, as_utc, parse_billing_event
from agendatobill.invoice_fields import InvoiceSchedule, archived_invoice_schedule, occurrence_invoice_schedule
from agendatobill.invoice_review import InvoiceHistory
from agendatobill.models import InvoiceDocument, IssuedLesson, db


_PDF_FIELDS = "pdf-fields"


@dataclass(frozen=True)
class LessonAlert:
    event_key: str
    title: str
    filename: str
    invoice_number: int | None
    original: InvoiceSchedule
    current: InvoiceSchedule
    current_seconds: float
    cancelled: bool


def _read_archive(filename):
    content = db.session.scalar(select(InvoiceDocument.content).where(InvoiceDocument.filename == filename))
    return archived_invoice_schedule(content)


def _write_original(row, schedule):
    row.original = json.dumps([schedule.date, schedule.duration])
    row.original_source = _PDF_FIELDS


def _new_issued_lesson(event, filename, schedule):
    row = IssuedLesson(event_key=event.key, filename=filename, latest=event.cache_line(), revision=uuid4().hex)
    _write_original(row, schedule)
    db.session.add(row)


def record_issued_lesson(event, filename):
    """Save the printed values in the same transaction as the PDF."""
    if event.key.startswith(STABLE_KEY_PREFIX):
        _new_issued_lesson(event, filename, occurrence_invoice_schedule(event))


def record_linked_lesson(event, filename):
    """Use only the original PDF to recover the fields of a linked invoice."""
    _new_issued_lesson(event, filename, _read_archive(filename))


def record_corrected_lesson(row, filename, schedule):
    """Compare future changes with the invoice that now applies to the occurrence."""
    row.filename = filename
    _write_original(row, schedule)


def tracked_occurrences():
    """Return lookup information for the last known occurrence of each issued lesson."""
    return [
        parse_billing_event(snapshot)
        for snapshot in db.session.scalars(
            select(IssuedLesson.latest).join(InvoiceDocument).where(~IssuedLesson.cancelled)
        )
    ]


def observe_issued_lessons(read):
    """Update issued lessons only from a successfully read calendar."""
    links = InvoiceHistory().links
    rows = {row.event_key: row for row in db.session.scalars(select(IssuedLesson).join(InvoiceDocument))}
    for row in rows.values():
        if row.original_source != _PDF_FIELDS:
            _write_original(row, _read_archive(row.filename))
    for event in read.occurrences:
        invoice = links.get(event.key)
        if not invoice:
            continue
        row = rows.get(event.key)
        if row is None:
            record_linked_lesson(event, invoice.filename)
            continue
        row.cancelled = False
        row.latest = event.cache_line()
    for key in read.cancelled:
        row = rows.get(key)
        if row:
            row.cancelled = True


def lesson_alerts():
    alerts = []
    for row, number in db.session.execute(select(IssuedLesson, InvoiceDocument.invoice_number).join(InvoiceDocument)):
        original = (
            InvoiceSchedule(*json.loads(row.original))
            if row.original_source == _PDF_FIELDS else _read_archive(row.filename)
        )
        latest = parse_billing_event(row.latest)
        current = occurrence_invoice_schedule(latest)
        if row.cancelled or not original.complete or original != current:
            elapsed = as_utc(latest.end) - as_utc(latest.start)
            alerts.append((latest.start, LessonAlert(
                row.event_key, latest.title, row.filename, number, original, current, elapsed.total_seconds(),
                row.cancelled,
            )))
    return [alert for _, alert in sorted(alerts, key=lambda entry: entry[0], reverse=True)]
