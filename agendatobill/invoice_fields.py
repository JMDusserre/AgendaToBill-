"""Read and compare the lesson date and duration printed on an invoice."""

import re
import zlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from agendatobill.billing import duration_hours, paris_date


_DATE = re.compile(r"\(Date du cours : (\d{2}/\d{2}/\d{4})\)\s+Tj\b")
_DURATION = re.compile(r"\(Durée : (\d+(?:[.,]\d{1,2})?) heure\\\(s\\\)\)\s+Tj\b")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class InvoiceSchedule:
    date: str | None
    duration: str | None

    @property
    def complete(self):
        return self.date is not None and self.duration is not None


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
