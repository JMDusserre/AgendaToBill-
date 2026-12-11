"""Prepare and issue corrections for previously billed lessons."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from agendatobill import pdf_generator
from agendatobill.billing import CALENDAR_CHANGED, duration_seconds, paris_date, parse_billing_event
from agendatobill.calendar_sync import CalendarError
from agendatobill.invoice_fields import archived_invoice_schedule, occurrence_invoice_schedule, pdf_plain_text
from agendatobill.issued_lessons import record_corrected_lesson
from agendatobill.models import InvoiceCorrection, InvoiceDocument, IssuedLesson, db, load_agenda_events

_AMOUNT = re.compile(r"[0-9]{1,9}(?:[.,][0-9]{1,2})?")
_PDF_LINE = re.compile(r"\(((?:[^\\()\r\n]|\\[^\r\n])*)\)\s+Tj\b")
_PDF_CREATION = re.compile(r"/CreationDate\s*\((D:[^()]+)\)")
_UNREADABLE_INVOICE = "Certaines mentions de la facture d’origine restent à vérifier avant d’émettre une correction."
_CENT = Decimal("0.01")
CORRECTION_CASES = {
    "test": "Facture fictive",
    "unpaid": "Facture émise et impayée",
    "paid": "Facture réglée en tout ou partie",
}


@dataclass(frozen=True)
class CorrectionStep:
    label: str
    amount: Decimal | None
    is_document: bool = True


def parse_corrected_amount(value):
    value = value.strip()
    if not value:
        return None
    if not _AMOUNT.fullmatch(value):
        raise ValueError("Saisis un montant en euros avec deux décimales au maximum.")
    return Decimal(value.replace(",", "."))


def original_invoice_amount(invoice):
    """Use the printed amount when readable, or the amount recorded at issuance."""
    printed = pdf_generator.amount_in_pdf_bytes(invoice.content)
    for value in (printed, invoice.montant):
        if value is not None:
            amount = Decimal(str(value))
            if amount.is_finite() and amount >= 0:
                return amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    return None


def suggested_amount(original, current, current_seconds, original_amount):
    if original_amount is None or not original.duration:
        return None
    original_hours = Decimal(original.duration)
    if original_hours <= 0 or current_seconds <= 0:
        return None
    if current.duration == original.duration:
        return original_amount
    new_hours = Decimal(str(current_seconds)) / 3600
    proportion = original_amount * new_hours / original_hours
    return proportion.quantize(_CENT, rounding=ROUND_HALF_UP)


def suggested_amounts(alerts):
    eligible = [alert for alert in alerts if not alert.cancelled and alert.original.duration]
    if not eligible:
        return {}
    filenames = {alert.filename for alert in eligible}
    invoices = InvoiceDocument.query.filter(InvoiceDocument.filename.in_(filenames))
    original_amounts = {invoice.filename: original_invoice_amount(invoice) for invoice in invoices}
    return {
        alert.event_key: suggested_amount(alert.original, alert.current, alert.current_seconds,
                                          original_amounts.get(alert.filename))
        for alert in eligible
    }


def lesson_available_for_correction(event_key):
    return any(
        event.get("event_key") == event_key and event.get("status") == "terminé" for event in load_agenda_events()
    )


def correction_steps(case, *, cancelled, original_amount, corrected_amount):
    """Describe the documents to prepare for the selected payment situation."""
    if case == "test":
        label = "Retirer le PDF fictif des archives" if cancelled else "Retirer le PDF fictif et reprendre la facturation"
        return [CorrectionStep(label, None, is_document=False)]
    if cancelled:
        return [CorrectionStep("Avoir intégral", original_amount)]
    if case == "unpaid":
        return [CorrectionStep("Facture rectificative", corrected_amount)]
    return [
        CorrectionStep("Avoir intégral", original_amount),
        CorrectionStep("Nouvelle facture", corrected_amount),
    ]


def _original_invoice_details(invoice):
    """Recover the original addressee and reference from an AgendaToBill PDF."""
    text = pdf_plain_text(invoice.content)
    lines = [re.sub(r"\\([\\()])", r"\1", line) for line in _PDF_LINE.findall(text)]

    def field(prefix):
        values = {line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)}
        if len(values) > 1:
            raise ValueError(_UNREADABLE_INVOICE)
        return next(iter(values), "")

    student = field("Élève : ")
    recipient = field("Facturé à : ")
    sender = field("SIREN : ")
    addresses = set()
    for index, line in enumerate(lines):
        if line.startswith("Facturé à : ") and index + 1 < len(lines):
            following = lines[index + 1:index + 3]
            if following[0] == "Détail de la prestation :":
                addresses.add("")
            elif len(following) == 2 and following[1] == "Détail de la prestation :":
                addresses.add(following[0])

    number = invoice.invoice_number
    printed = set(pdf_generator.INVOICE_NUMBER_LABEL.findall(text))
    printed_number = next(iter(printed)) if len(printed) == 1 else ""
    if not all((student, recipient, sender, number)) or len(addresses) != 1 or printed_number.lstrip("0") != str(number):
        raise ValueError(_UNREADABLE_INVOICE)
    _, current_siren, _, _ = pdf_generator.invoice_issuer()
    if "".join(sender.split()) != "".join(current_siren.split()):
        raise ValueError("Le SIREN de la facture d’origine diffère de celui de cet espace. Vérifie le prestataire.")

    issue_date = field("Date d'émission : ")
    try:
        if issue_date:
            datetime.strptime(issue_date, "%d/%m/%Y")
        else:
            # Older native PDFs recorded the issue date only in their metadata.
            timestamps = set(_PDF_CREATION.findall(text))
            if len(timestamps) != 1:
                raise ValueError
            stamp = next(iter(timestamps)).replace("'", "")
            issue_date = paris_date(datetime.strptime(stamp, "D:%Y%m%d%H%M%S%z"))
    except ValueError:
        raise ValueError(_UNREADABLE_INVOICE) from None

    return student, recipient, next(iter(addresses)), f"facture n° {printed_number} du {issue_date}"


def issue_correction(event_key, filename, case, *, custom_amount=None):
    """Archive the correction in the caller's locked calendar transaction."""
    row = db.session.get(IssuedLesson, event_key, populate_existing=True)
    if row is None or row.filename != filename or row.cancelled:
        raise CalendarError(CALENDAR_CHANGED)
    if not lesson_available_for_correction(event_key):
        raise CalendarError("Le cours doit être terminé et présent dans l’agenda synchronisé pour corriger la facture.")

    invoice = db.session.get(InvoiceDocument, filename, with_for_update=True, populate_existing=True)
    if invoice is None or db.session.get(InvoiceCorrection, filename) is not None:
        raise CalendarError(CALENDAR_CHANGED)
    event = parse_billing_event(row.latest)
    original = archived_invoice_schedule(invoice.content)
    current = occurrence_invoice_schedule(event)
    if not original.complete:
        raise ValueError(_UNREADABLE_INVOICE)
    if original == current:
        raise CalendarError(CALENDAR_CHANGED)

    original_amount = original_invoice_amount(invoice)
    amount = custom_amount
    if amount is None:
        amount = suggested_amount(original, current, duration_seconds(event.start, event.end), original_amount)
        if amount is None:
            raise ValueError("Aucun montant automatique n’est disponible. Saisis le montant corrigé.")

    student, recipient, address, reference = _original_invoice_details(invoice)
    credit = None
    if case == "paid":
        if original_amount is None:
            raise ValueError(_UNREADABLE_INVOICE)
        credit = pdf_generator.generate_pdf_invoice(
            student, original.date, Decimal(original.duration), original_amount, recipient, address,
            reference=f"Avoir intégral sur la {reference}", credit=True,
        )
        credit_number = db.session.get(InvoiceDocument, credit).invoice_number
        reference = f"Suite à l'avoir n° {credit_number} sur la {reference}"
    else:
        reference = f"Annule et remplace la {reference}"
    replacement = pdf_generator.generate_pdf_invoice(
        student, current.date, Decimal(current.duration), amount, recipient, address,
        event.start, event.end, event_key, reference=reference, replacement=case == "unpaid",
    )
    db.session.flush()
    db.session.add(InvoiceCorrection(original_filename=filename, replacement_filename=replacement, credit_filename=credit))
    record_corrected_lesson(row, replacement, current)
    return replacement
