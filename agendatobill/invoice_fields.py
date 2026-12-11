"""Read the fields recorded on archived invoices."""

import re
import zlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from agendatobill.billing import duration_hours, paris_date


_DATE = re.compile(r"\(Date du cours : (\d{2}/\d{2}/\d{4})\)\s+Tj\b")
_DURATION = re.compile(r"\(Durée : (\d+(?:[.,]\d{1,2})?) heure\\\(s\\\)\)\s+Tj\b")
_PDF_LINE = re.compile(r"\(((?:[^\\()\r\n]|\\[^\r\n])*)\)\s+Tj\b")
_PDF_CREATION = re.compile(r"/CreationDate\s*\((D:[^()]+)\)")
INVOICE_NUMBER_LABEL = re.compile(r"\((?:Facture|Avoir) n° ([0-9]+)\)\s+Tj\b")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class InvoiceSchedule:
    date: str | None
    duration: str | None

    @property
    def complete(self):
        return self.date is not None and self.duration is not None


@dataclass(frozen=True)
class InvoiceHeader:
    number: str | None
    client: str | None
    issue_date: str | None


def printed_duration(hours):
    return f"{hours:.2f}"


def round_amount(amount):
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def amount_at_hourly_rate(hourly_rate, seconds):
    return round_amount(hourly_rate * seconds / 3600)


def occurrence_invoice_schedule(event):
    return InvoiceSchedule(paris_date(event.start), printed_duration(duration_hours(event.start, event.end)))


def pdf_plain_text(content):
    raw = bytes(content or b"")
    chunks = [raw]
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.S):
        data = match.group(1)
        try:
            chunks.append(zlib.decompress(data))
        except zlib.error:
            chunks.append(data)
    return b"\n".join(chunks).decode("latin-1", "replace")


def pdf_lines(text):
    return [re.sub(r"\\([\\()])", r"\1", line) for line in _PDF_LINE.findall(text)]


def invoice_issue_date(text, lines):
    dates = {line.removeprefix("Date d'émission : ").strip() for line in lines if line.startswith("Date d'émission : ")}
    try:
        if dates:
            if len(dates) == 1:
                date = next(iter(dates))
                datetime.strptime(date, "%d/%m/%Y")
                return date
        else:
            # Older AgendaToBill PDFs recorded the issue date in their metadata.
            timestamps = set(_PDF_CREATION.findall(text))
            if len(timestamps) == 1 and "Détail de la prestation :" in lines:
                stamp = next(iter(timestamps)).replace("'", "")
                return paris_date(datetime.strptime(stamp, "D:%Y%m%d%H%M%S%z"))
    except ValueError:
        return None
    return None


def archived_invoice_header(content, stored_number):
    """Use the billed recipient and number in the PDF, independent of client edits."""
    text = pdf_plain_text(content)
    lines = pdf_lines(text)
    printed_numbers = set(INVOICE_NUMBER_LABEL.findall(text))
    number = str(stored_number) if stored_number else None
    if printed_numbers:
        printed = next(iter(printed_numbers)) if len(printed_numbers) == 1 else ""
        digits = printed.lstrip("0")
        number = printed if digits and (number is None or digits == number) else None
    recipients = {line.removeprefix("Facturé à : ").strip() for line in lines if line.startswith("Facturé à : ")}
    recipient = next(iter(recipients)) if len(recipients) == 1 else None
    return InvoiceHeader(number, recipient or None, invoice_issue_date(text, lines))


def archived_invoice_schedule(content):
    """Keep unknown or contradictory fields empty instead of inferring them."""
    text = pdf_plain_text(content)
    dates = set(_DATE.findall(text))
    durations = {printed_duration(Decimal(value.replace(",", "."))) for value in _DURATION.findall(text)}
    date = next(iter(dates)) if len(dates) == 1 else None
    if date:
        try:
            datetime.strptime(date, "%d/%m/%Y")
        except ValueError:
            date = None
    return InvoiceSchedule(date, next(iter(durations)) if len(durations) == 1 else None)
