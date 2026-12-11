"""Create invoice PDFs and maintain the archive and monthly billing summary."""

import os
import re
from datetime import datetime, timezone
from decimal import Decimal

from fpdf import FPDF
from flask import current_app
from sqlalchemy import func, select, text, update

from agendatobill.billing import (
    ASSIGNED_CLIENT_MISSING,
    CALENDAR_CHANGED,
    PARIS,
    display_name,
    duration_hours,
    duration_seconds,
    event_status,
    invoice_basename,
    match_invoice_client,
    paris_date,
    parse_billing_event,
)
from agendatobill.invoice_fields import pdf_plain_text, printed_duration
from agendatobill.invoice_review import MISSING_ARCHIVE, REVIEW_REQUIRED, InvoiceHistory
from agendatobill.issued_lessons import record_issued_lesson
from agendatobill.models import (
    RAW_EVENTS_KEY,
    EventClientAssignment,
    InvoiceCorrection,
    InvoiceCounter,
    InvoiceDocument,
    InvoicedEvent,
    LegacyInvoiceMatch,
    Student,
    cache_text,
    db,
    invoiced_keys,
    lock_calendar_revision,
    students_map,
)
from agendatobill.profiles import profile_env

RECAP_FILENAME = "recapitulatif_urssaf.txt"
RECAP_FAILED = "Le récapitulatif URSSAF n’a pas été actualisé. Tu peux le recalculer depuis les archives."
FRENCH_MONTHS = [
    "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
    "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
]
_AMOUNT_IN_PDF = re.compile(r"Montant total[^:\r\n]{0,30}:\s*([0-9]+[.,][0-9]{2})\s+EUR\b")
_COURSE_STAMP = re.compile(r"(\d{2})-(\d{2})-(\d{4})(?:_(\d{4}))?")
_NUMBER_SUFFIX = re.compile(r"_n([0-9]+)(?:_[0-9]+)?\.pdf\Z", re.IGNORECASE)
INVOICE_NUMBER_LABEL = re.compile(r"\((?:Facture|Avoir) n° ([0-9]+)\)\s+Tj\b")


class InvoiceNumberingError(Exception):
    """An archived invoice needs verification before the counter can be initialized."""


class InvoiceIssuerError(Exception):
    """The workspace must be configured with its own invoice issuer."""


def course_moment(filename, created_at=None):
    """Read the lesson date from the filename, falling back to the storage date."""
    match = _COURSE_STAMP.search(filename or "")
    if match:
        day, month, year, hm = match.groups()
        hour = int(hm[:2]) if hm else 0
        minute = int(hm[2:]) if hm else 0
        try:
            return datetime(int(year), int(month), int(day), hour, minute, tzinfo=PARIS)
        except ValueError:
            pass
    if created_at is None:
        return None
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(PARIS)


def amount_in_pdf_bytes(content):
    match = _AMOUNT_IN_PDF.search(pdf_plain_text(content))
    if not match:
        return None
    return float(match.group(1).replace(",", "."))


def pdf_text(value):
    return (value or "").encode("latin-1", "replace").decode("latin-1")


def starting_invoice_number():
    raw = (profile_env("STARTING_INVOICE_NUMBER") or "1").strip()
    try:
        number = int(raw)
    except ValueError:
        number = 1
    return number if number > 0 else 1


def archived_invoice_max():
    """Read the highest verified invoice number without changing any archive."""
    archives = (
        db.session.query(InvoiceDocument.filename, InvoiceDocument.invoice_number, InvoiceDocument.content)
        .filter(func.lower(InvoiceDocument.filename).endswith(".pdf"))
        .order_by(InvoiceDocument.filename)
        .yield_per(50)
    )
    highest = 0
    for filename, number, content in archives:
        suffix = _NUMBER_SUFFIX.search(filename)
        printed = {label.lstrip("0") for label in INVOICE_NUMBER_LABEL.findall(pdf_plain_text(content))}
        if (
            not isinstance(number, int)
            or number < 1
            or suffix is None
            or suffix.group(1).lstrip("0") != str(number)
            or printed != {str(number)}
        ):
            raise InvoiceNumberingError(
                f"Numérotation bloquée : vérifie l’archive « {filename} ». "
                "Le numéro est manquant ou incohérent entre la base, le nom du fichier et le PDF."
            )
        highest = max(highest, number)
    return highest


def ensure_invoice_counter():
    """Initialize the counter in the caller's transaction before issuing or deleting."""
    # The insert lets one transaction inspect and seed the archive at a time.
    inserted = db.session.execute(text(
        "INSERT INTO invoice_counter (id, last_number) VALUES (1, 0) "
        "ON CONFLICT (id) DO NOTHING RETURNING id"
    )).scalar_one_or_none()
    if inserted is not None:
        last_number = archived_invoice_max() or (starting_invoice_number() - 1)
        db.session.execute(
            update(InvoiceCounter).where(InvoiceCounter.id == 1).values(last_number=last_number)
        )


def next_invoice_number():
    """Reserve a number in the transaction that will persist the invoice."""
    ensure_invoice_counter()
    return db.session.execute(
        update(InvoiceCounter)
        .where(InvoiceCounter.id == 1)
        .values(last_number=InvoiceCounter.last_number + 1)
        .returning(InvoiceCounter.last_number)
    ).scalar_one()


def unique_invoice_filename(basename):
    if db.session.get(InvoiceDocument, basename) is None:
        return basename
    stem, ext = os.path.splitext(basename)
    index = 2
    while db.session.get(InvoiceDocument, f"{stem}_{index}{ext}") is not None:
        index += 1
    return f"{stem}_{index}{ext}"


def invoice_issuer():
    name = (profile_env("INVOICE_ISSUER_NAME") or "").strip()
    siren = (profile_env("INVOICE_ISSUER_SIREN") or "").strip()
    if name and siren:
        registration_note = (profile_env("INVOICE_REGISTRATION_NOTE") or "").strip()
        vat_note = (profile_env("INVOICE_VAT_NOTE") or "").strip()
        return name, siren, registration_note, vat_note
    if name or siren or current_app.config.get("REQUIRE_INVOICE_ISSUER"):
        raise InvoiceIssuerError(
            "Facturation bloquée : renseignez le nom et le SIREN du prestataire de cet espace."
        )
    return (
        "Jean-Michel Dusserre",
        "912 347 028",
        "Dispensé de l'immatriculation au RCS et au RM",
        "TVA non applicable, art. 293 B du CGI.",
    )


def generate_pdf_invoice(student_name, date_str, duration, montant, parent="", adresse="", start=None, end=None,
                         event_key=None, *, reference=None, replacement=False, credit=False, hourly_rate=None):
    issuer_name, issuer_siren, registration_note, vat_note = invoice_issuer()
    number = next_invoice_number()
    issued_at = datetime.now(timezone.utc)
    pdf = FPDF()
    pdf.set_creation_date(issued_at)
    pdf.add_page()

    title = "AVOIR INTEGRAL" if credit else "FACTURE / RECU DE COURS"
    if replacement:
        title = "FACTURE RECTIFICATIVE"
    pdf.set_font("Helvetica", style="B", size=16)
    pdf.cell(200, 10, txt=title, ln=True, align="C")
    pdf.ln(4)
    pdf.set_font("Helvetica", style="B", size=12)
    number_label = "Avoir" if credit else "Facture"
    pdf.cell(200, 8, txt=pdf_text(f"{number_label} n° {number}"), ln=True, align="C")
    pdf.ln(6)

    pdf.set_font("Helvetica", size=11)
    pdf.cell(200, 6, txt=pdf_text(f"Date d'émission : {paris_date(issued_at)}"), ln=True)
    if reference:
        pdf.cell(200, 6, txt=pdf_text(reference), ln=True)
        pdf.ln(4)
    pdf.cell(200, 6, txt=pdf_text(f"Prestataire : {issuer_name}"), ln=True)
    pdf.cell(200, 6, txt=pdf_text(f"SIREN : {issuer_siren}"), ln=True)
    if registration_note:
        pdf.cell(200, 6, txt=pdf_text(registration_note), ln=True)
    pdf.ln(15)

    pdf.set_font("Helvetica", style="B", size=12)
    client_name = parent if parent else student_name
    pdf.cell(200, 8, txt=pdf_text(f"Facturé à : {client_name}"), ln=True)

    pdf.set_font("Helvetica", size=11)
    if adresse:
        pdf.cell(200, 6, txt=pdf_text(adresse), ln=True)
    pdf.ln(10)

    pdf.set_font("Helvetica", style="B", size=12)
    pdf.cell(200, 8, txt=pdf_text("Détail de la prestation :"), ln=True)
    pdf.set_font("Helvetica", size=11)
    pdf.cell(200, 6, txt=pdf_text(f"Élève : {student_name}"), ln=True)
    pdf.cell(200, 6, txt=pdf_text(f"Date du cours : {date_str}"), ln=True)
    pdf.cell(200, 6, txt=pdf_text(f"Durée : {printed_duration(duration)} heure(s)"), ln=True)
    pdf.ln(10)

    pdf.set_font("Helvetica", style="B", size=14)
    total_label = "Montant total de l'avoir" if credit else "Montant total à régler"
    pdf.cell(200, 10, txt=pdf_text(f"{total_label} : {montant:.2f} EUR"), ln=True)
    pdf.ln(5)

    pdf.set_font("Helvetica", style="I", size=10)
    if vat_note:
        pdf.cell(200, 6, txt=pdf_text(vat_note), ln=True)
    if not credit:
        pdf.cell(200, 6, txt=pdf_text("Paiement à réception par virement bancaire ou espèces."), ln=True)

    lesson_seconds = None
    if start is not None and end is not None:
        filename = invoice_basename(client_name, start, end)
        lesson_seconds = duration_seconds(start, end)
    else:
        safe_name = client_name.replace(" ", "_").replace("/", "-")
        safe_date = date_str.replace("/", "-")
        filename = f"Facture_{safe_name}_{safe_date}.pdf"
    if credit:
        filename = f"Avoir_{filename.removeprefix('Facture_')}"

    stem, ext = os.path.splitext(filename)
    filename = unique_invoice_filename(f"{stem}_n{number}{ext}")
    payload = bytes(pdf.output())
    db.session.add(InvoiceDocument(
        filename=filename,
        content=payload,
        created_at=issued_at,
        invoice_number=number,
        montant=float(montant),
        event_key=event_key,
        hourly_rate=str(hourly_rate) if hourly_rate is not None else None,
        lesson_duration_seconds=str(lesson_seconds) if lesson_seconds is not None else None,
    ))
    return filename


def store_recap(text):
    payload = text.encode("utf-8")
    row = db.session.get(InvoiceDocument, RECAP_FILENAME)
    if row is None:
        db.session.add(InvoiceDocument(
            filename=RECAP_FILENAME,
            content=payload,
            created_at=datetime.now(timezone.utc),
        ))
        return
    if bytes(row.content or b"") == payload:
        return
    row.content = payload


def invoice_amount(row):
    """Recover the amount from the PDF when a legacy document lacks metadata."""
    if row.montant is not None:
        return float(row.montant)
    amount = amount_in_pdf_bytes(row.content)
    if amount is None:
        return None
    row.montant = amount
    return amount


def effective_invoices():
    """Count the applicable charge once while keeping every PDF in the archive."""
    return InvoiceDocument.query.filter(
        InvoiceDocument.filename.endswith(".pdf"),
        InvoiceDocument.filename.not_in(select(InvoiceCorrection.original_filename)),
        InvoiceDocument.filename.not_in(
            select(InvoiceCorrection.credit_filename).where(InvoiceCorrection.credit_filename.is_not(None))
        ),
    )


def refresh_urssaf_recap():
    """Summarize invoiced amounts by lesson month."""
    rows = effective_invoices().all()
    totals = {}
    for row in rows:
        amount = invoice_amount(row)
        moment = course_moment(row.filename, row.created_at)
        if amount is None or moment is None:
            continue
        key = (moment.year, moment.month)
        totals[key] = totals.get(key, 0.0) + amount

    lines = [
        "=== RECAPITULATIF URSSAF ===\n\n",
        "Somme des factures générées, pour la déclaration.\n\n",
    ]
    grand = 0.0
    for year, month in sorted(totals, reverse=True):
        amount = totals[(year, month)]
        grand += amount
        lines.append(f"- {FRENCH_MONTHS[month - 1]} {year} : {amount:.2f} EUR\n")
    if not totals:
        lines.append("Aucune facture générée.\n")
    lines.append(f"\nTOTAL FACTURE : {grand:.2f} EUR\n")
    store_recap("".join(lines))
    db.session.commit()


def try_refresh_urssaf_recap():
    """Keep archived invoices committed if rebuilding the summary fails."""
    try:
        refresh_urssaf_recap()
    except Exception:
        db.session.rollback()
        current_app.logger.error("Could not rebuild the URSSAF summary.")
        return False
    return True


def process_events(selected_keys, *, calendar_revision=None):
    """Generate invoices for the selected, known and previously unbilled lessons."""
    result = {"created": 0, "skipped": 0, "warnings": [], "files": [], "recap_failed": False}
    selected = {key for key in (selected_keys or []) if key}

    raw_events = cache_text(RAW_EVENTS_KEY)
    if raw_events is None:
        result["warnings"].append("Aucun événement synchronisé.")
        return result
    if not selected:
        return result

    lines = raw_events.strip().split("\n")
    invoiced = invoiced_keys()
    result["skipped"] = len(selected & invoiced)
    selected -= invoiced

    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            event = parse_billing_event(line)
            start, end, raw_name, key = event.start, event.end, event.title, event.key
            if key not in selected:
                continue
            if calendar_revision is not None and event_status(start, end) != "terminé":
                result["warnings"].append(CALENDAR_CHANGED)
                continue

            duration = duration_hours(start, end)
            if duration <= 0:
                result["warnings"].append(f"Durée invalide pour {raw_name}.")
                continue

            if calendar_revision is not None and not lock_calendar_revision(calendar_revision):
                db.session.rollback()
                result["warnings"].append(CALENDAR_CHANGED)
                break
            history = InvoiceHistory()
            match = db.session.get(LegacyInvoiceMatch, key, populate_existing=True)
            if key in history.links or (match and match.confirmed) or db.session.get(InvoicedEvent, key) is not None:
                db.session.rollback()
                result["skipped"] += 1
                continue

            assignment = db.session.get(EventClientAssignment, key, populate_existing=True)
            student_key, error = match_invoice_client(raw_name, students_map(), assignment)
            if error:
                db.session.rollback()
                result["warnings"].append(error)
                continue

            student = db.session.get(Student, student_key, with_for_update=True, populate_existing=True)
            if student is None:
                db.session.rollback()
                result["warnings"].append(ASSIGNED_CLIENT_MISSING)
                continue
            missing_archive = history.missing_archive(key)
            if missing_archive or history.candidates(event, student.nom, student.parent):
                db.session.rollback()
                result["warnings"].append(MISSING_ARCHIVE if missing_archive else REVIEW_REQUIRED)
                continue
            if student.tarif is None:
                db.session.rollback()
                result["warnings"].append(f"Tarif manquant pour {student_key}.")
                continue

            filename = generate_pdf_invoice(
                display_name(student.nom),
                paris_date(start),
                duration,
                duration * student.tarif,
                student.parent or "",
                student.adresse or "",
                start,
                end,
                key,
                hourly_rate=Decimal(str(student.tarif)),
            )
            # Insert the PDF before its schedule record, then commit both with the billed marker.
            db.session.flush()
            record_issued_lesson(event, filename)
            db.session.add(InvoicedEvent(event_key=key))
            db.session.commit()
            selected.discard(key)

            result["created"] += 1
            result["files"].append(filename)
        except (InvoiceNumberingError, InvoiceIssuerError) as exc:
            db.session.rollback()
            result["warnings"].append(str(exc))
            break
        except Exception as exc:
            db.session.rollback()
            result["warnings"].append(f"Ligne {line_number} ignorée : {exc}")

    if result["created"] > 0:
        result["recap_failed"] = not try_refresh_urssaf_recap()

    print(f"Termine. {result['created']} facture(s), {result['skipped']} deja facturee(s).")
    return result
