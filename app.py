"""Flask entry point, request handlers and page data."""

import io
import math
import os
import secrets
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlparse

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from sqlalchemy import delete, or_
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.serving import WSGIRequestHandler

import agendatobill.pdf_generator as pdf_generator
from agendatobill import google_sign_in
from agendatobill.billing import (
    CALENDAR_CHANGED,
    PARIS,
    display_name,
    duration_hours,
    file_matches_person,
    fold_name,
    lesson_time_slot,
    match_invoice_client,
    parse_billing_event,
    pre_selected,
    suggested_client_name,
)
from agendatobill.calendar_settings import FLOW_SESSION_KEY, discard_google_flow, settings
from agendatobill.calendar_sources import (
    PROVIDER_LABELS,
    STALE_AGENDA,
    UNAVAILABLE_SNAPSHOT,
    CalendarSyncResult,
    active_provider,
    current_connection,
    sync_active_calendar,
)
from agendatobill.calendar_sync import CalendarError
from agendatobill.database import database_uri, initialize_database
from agendatobill.google_oauth import GoogleRequestError
from agendatobill.invoice_corrections import (
    CORRECTION_CASES,
    correction_steps,
    issue_correction,
    lesson_available_for_correction,
    original_invoice_amount,
    parse_corrected_amount,
    suggested_amount,
    suggested_amounts,
)
from agendatobill.invoice_fields import archived_invoice_header
from agendatobill.invoice_review import MISSING_ARCHIVE, REVIEW_REQUIRED, InvoiceHistory
from agendatobill.issued_lessons import lesson_alerts, record_linked_lesson
from agendatobill.models import (
    BILLING_SNAPSHOT_KEY,
    RAW_EVENTS_KEY,
    EventClientAssignment,
    InvoiceCorrection,
    InvoiceDocument,
    InvoiceReview,
    InvoicedEvent,
    IssuedLesson,
    LegacyInvoiceMatch,
    Student,
    cache_text,
    db,
    invoiced_keys,
    load_agenda_events,
    lock_calendar_revision,
    reassign_event_clients,
    students_map,
)
from agendatobill.paths import env_file
from agendatobill.profiles import profile_env

load_dotenv(env_file(), override=True)

SIGN_IN_ENDPOINTS = {"login", "google_login_start", "google_login_callback"}
SECONDARY_PREFIX = "JEAN_MICHEL_"
SECONDARY_PATH = "/jean-michel"


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def validate_csrf():
    token = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not token or not expected or not secrets.compare_digest(token, expected):
        abort(400)


def inject_csrf():
    return {"csrf_token": csrf_token()}


def app_credentials():
    load_dotenv(env_file(), override=True)
    username = (profile_env("APP_USERNAME") or current_app.config["DEFAULT_APP_USERNAME"]).strip()
    password = (profile_env("APP_PASSWORD") or "").strip()
    return username, password


def same_text(given, expected, ignore_case=False):
    given = (given or "").strip()
    expected = (expected or "").strip()
    if ignore_case:
        given = given.casefold()
        expected = expected.casefold()
    if not expected or len(given) != len(expected):
        return False
    return secrets.compare_digest(given.encode(), expected.encode())


def require_login():
    if request.method == "POST":
        validate_csrf()
    if request.endpoint in SIGN_IN_ENDPOINTS or request.endpoint == "static":
        return
    if not session.get("logged_in"):
        return redirect(url_for("login"))


def protect_sign_in_responses(response):
    if request.endpoint in SIGN_IN_ENDPOINTS:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


def safe_filename(filename):
    return bool(filename) and os.path.basename(filename) == filename and not filename.startswith(".")


def redirect_back(fallback):
    parsed = urlparse(request.referrer or "")
    within_workspace = parsed.path.startswith(f"{request.script_root}/")
    if parsed.netloc == request.host and within_workspace and not parsed.path.startswith("//"):
        query = f"?{parsed.query}" if parsed.query else ""
        return redirect(parsed.path + query)
    return redirect(fallback)


def unique_notes(notes):
    seen = set()
    ordered = []
    for note in notes:
        if note and note not in seen:
            seen.add(note)
            ordered.append(note)
    return ordered


def get_preview_data(student_db):
    """Build selectable rows from the cached events using the current student rates."""
    assignments = {row.event_key: row for row in EventClientAssignment.query.all()}
    invoiced = invoiced_keys()
    preview_data = []
    warnings = []
    total_cents = 0
    raw_events = cache_text(RAW_EVENTS_KEY)
    if raw_events is None:
        return [], 0, ["Aucun événement synchronisé."]
    history = InvoiceHistory()
    lines = raw_events.strip().split("\n")

    for line in lines:
        if not line.strip():
            continue
        try:
            event = parse_billing_event(line)
        except ValueError as exc:
            warnings.append(str(exc))
            continue
        start, end, raw_name, key = event.start, event.end, event.title, event.key
        if key in invoiced:
            continue
        duration = duration_hours(start, end)
        if duration <= 0:
            warnings.append(f"Durée invalide pour {raw_name}.")
            continue
        assignment = assignments.get(key)
        student_key, note = match_invoice_client(raw_name, student_db, assignment)
        client = student_db.get(student_key, {})
        rate = client.get("tarif")
        candidates = history.candidates(event, student_key, client.get("parent"))
        missing_archive = history.missing_archive(key)
        review_required = bool(candidates) or missing_archive
        calculated_amount = duration * rate if rate is not None and not review_required else None
        billable = calculated_amount is not None and math.isfinite(calculated_amount)
        if student_key is not None and rate is None:
            note = f"Tarif manquant pour {student_key}."
        elif calculated_amount is not None and not billable:
            note = f"Montant non calculable pour {student_key}."
        amount = f"{calculated_amount:.2f}" if billable else None
        amount_cents = int(Decimal(amount) * 100) if amount is not None else None
        if amount_cents is not None:
            total_cents += amount_cents
        preview_data.append({
            "occurrence": event,
            "event_key": key,
            "anchor": f"course-{sha256(key.encode()).hexdigest()}",
            "pre_selected": billable and (assignment is not None or pre_selected(raw_name, student_db)),
            "billable": billable,
            "can_associate": assignment is not None or student_key is None,
            "review_required": review_required,
            "historical_candidates": candidates,
            "review_note": MISSING_ARCHIVE if missing_archive else REVIEW_REQUIRED,
            "associated_client": student_key if assignment is not None else None,
            "event_title": raw_name,
            "suggested_client_name": suggested_client_name(raw_name),
            "lesson_time": lesson_time_slot(start, end),
            "nom": display_name(student_key) if student_key is not None else raw_name,
            "duree": f"{duration:.2f}",
            "rate": f"{rate:.2f}" if billable else None,
            "amount_cents": amount_cents,
            "note": note,
        })
    return preview_data, total_cents, unique_notes(warnings)


FRENCH_MONTHS = [
    "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
    "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
]


def month_label(moment):
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(PARIS)
    return f"{FRENCH_MONTHS[moment.month - 1]} {moment.year}"


def list_archives_with_info(search_query, totals):
    documents = InvoiceDocument.query.order_by(InvoiceDocument.created_at.desc()).all()
    corrections = {}
    invoice_kinds = {}
    issued_corrections = InvoiceCorrection.query.all()
    for correction in issued_corrections:
        kind = "Nouvelle facture" if correction.credit_filename else "Facture rectificative"
        invoice_kinds[correction.replacement_filename] = kind
        corrections[correction.replacement_filename] = ("Voir la facture d’origine", correction.original_filename)
        if correction.credit_filename:
            invoice_kinds[correction.credit_filename] = "Avoir intégral"
            corrections[correction.credit_filename] = ("Voir la facture d’origine", correction.original_filename)
    for correction in issued_corrections:
        label = "Créditée · Voir la nouvelle facture" if correction.credit_filename else "Remplacée · Voir la rectificative"
        corrections[correction.original_filename] = (label, correction.replacement_filename)
    by_month = {}
    other_documents = []
    invoice_count = 0

    for document in documents:
        filename = document.filename
        if not filename.lower().endswith(".pdf"):
            label = "Récapitulatif URSSAF" if filename == pdf_generator.RECAP_FILENAME else filename
            if not search_query or search_query in filename.lower() or search_query in label.lower():
                other_documents.append({"filename": filename, "label": label})
            continue

        kind = invoice_kinds.get(filename, "Facture")
        invoice_count += kind != "Avoir intégral"
        header = archived_invoice_header(document.content, document.invoice_number)
        number_label = f"n° {header.number}" if header.number else ""
        search_fields = (filename, header.client or "", header.issue_date or "", number_label)
        if search_query and not any(search_query in field.lower() for field in search_fields):
            continue
        month = month_label(pdf_generator.course_moment(filename, document.created_at))
        group = by_month.setdefault(month, {"month": month, "files": []})
        amount = original_invoice_amount(document)
        group["files"].append({
            "filename": filename,
            "header": header,
            "kind": kind,
            "amount_cents": int(amount * 100) if amount is not None else None,
            "correction": corrections.get(filename),
        })

    for group in by_month.values():
        group["urssaf"] = f"{totals.get(group['month'], 0.0):.2f}"

    return list(by_month.values()), other_documents, invoice_count


def billing_activity(monthly_totals):
    """Prepare the six latest months using the existing billed-amount summary."""
    now = datetime.now(PARIS)
    current_month = now.year * 12 + now.month - 1
    months = []
    for offset in range(5, -1, -1):
        year, month = divmod(current_month - offset, 12)
        label = f"{FRENCH_MONTHS[month]} {year}"
        amount = monthly_totals.get(label, 0)
        cents = int(Decimal(f"{amount:.2f}") * 100) if math.isfinite(amount) else 0
        months.append({"label": label, "short_label": FRENCH_MONTHS[month][:3], "cents": cents})
    peak = max(month["cents"] for month in months)
    if peak > 0 and all(month["cents"] >= 0 for month in months):
        for month in months:
            month["percent"] = round(month["cents"] * 100 / peak)
        return months[-1]["cents"], months
    return months[-1]["cents"], []


def login():
    if request.method == "POST":
        expected_username, expected_password = app_credentials()
        username_ok = same_text(request.form.get("username", ""), expected_username, ignore_case=True)
        password_ok = same_text(request.form.get("password", ""), expected_password)
        if username_ok and password_ok:
            return _complete_sign_in(expected_username)
        flash("Nom ou mot de passe incorrect.")
    return render_template(
        "login.html",
        google_sign_in_ready=google_sign_in.configured(),
        profile_name=app_credentials()[0],
        profile_link=current_app.config.get("PROFILE_LINK"),
    )


def google_login_start():
    if not google_sign_in.configured():
        flash("La connexion Google reste à configurer dans .env.")
        return redirect(url_for("login"))
    try:
        return redirect(google_sign_in.start())
    except (CalendarError, SQLAlchemyError):
        db.session.rollback()
        flash("Impossible de démarrer la connexion Google. Réessaie.")
        return redirect(url_for("login"))


def google_login_callback():
    if not google_sign_in.configured():
        return redirect(url_for("login"))
    try:
        code = request.args.get("code") if not request.args.get("error") else None
        google_sign_in.complete(request.args.get("state", ""), code)
    except (CalendarError, GoogleRequestError, google_sign_in.GoogleSignInError) as exc:
        db.session.rollback()
        flash(str(exc))
        return redirect(url_for("login"))
    except SQLAlchemyError:
        db.session.rollback()
        flash("Impossible d’enregistrer la connexion Google. Réessaie.")
        return redirect(url_for("login"))
    username, _ = app_credentials()
    return _complete_sign_in(username)


def _clear_session():
    if FLOW_SESSION_KEY in session or google_sign_in.FLOW_SESSION_KEY in session:
        discard_google_flow()
        google_sign_in.discard_flow()
        db.session.commit()
    session.clear()


def _complete_sign_in(username):
    _clear_session()
    session["logged_in"] = True
    session["username"] = username
    csrf_token()
    destination = "index" if active_provider(current_connection()) else "calendar_settings.index"
    return redirect(url_for(destination))


def logout():
    _clear_session()
    return redirect(url_for("login"))


def index():
    search_query = request.args.get("search", "").strip().lower()
    if not search_query:
        sync = sync_active_calendar()
    elif cache_text(BILLING_SNAPSHOT_KEY) == UNAVAILABLE_SNAPSHOT:
        sync = CalendarSyncResult([STALE_AGENDA])
    else:
        sync = CalendarSyncResult([], current_connection().revision)
    connection = current_connection()
    provider = active_provider(connection)
    calendar_ready = bool(provider and sync.revision == connection.revision)
    student_db = {}
    if calendar_ready:
        student_db = students_map()
        preview_data, pending_cents, warnings = get_preview_data(student_db)
    else:
        preview_data, pending_cents, warnings = [], 0, []
    alerts = lesson_alerts()
    monthly_totals = urssaf_totals()
    archives, other_documents, invoice_count = list_archives_with_info(search_query, monthly_totals)
    month_total, activity = billing_activity(monthly_totals)
    return render_template(
        "invoices.html",
        page="factures",
        preview_data=preview_data,
        lesson_alerts=alerts,
        correction_amounts=suggested_amounts(alerts),
        pending_cents=pending_cents,
        archives=archives,
        other_documents=other_documents,
        invoice_count=invoice_count,
        month_total=month_total,
        activity=activity,
        calendar_ready=calendar_ready,
        provider_label=PROVIDER_LABELS.get(provider),
        completed_count=sum(event.get("status") == "terminé" for event in load_agenda_events()) if calendar_ready else None,
        search_query=search_query,
        calendar_revision=connection.revision,
        students=student_db,
        show_client_picker=any(row["can_associate"] for row in preview_data),
        notices=unique_notes(sync.notices + warnings),
    )


def agenda():
    provider = active_provider(current_connection())
    if not provider:
        return redirect(url_for("calendar_settings.index"))
    sync = sync_active_calendar()
    return render_template(
        "agenda.html",
        page="agenda",
        agenda_events=load_agenda_events(),
        provider_label=PROVIDER_LABELS.get(provider),
        calendar_ready=sync.revision is not None,
        notices=sync.notices,
    )


def clients():
    students = students_map()
    filenames = [
        row.filename
        for row in InvoiceDocument.query.order_by(InvoiceDocument.created_at.desc()).all()
        if row.filename.endswith(".pdf")
    ]
    client_invoices = {}
    for nom, data in students.items():
        parent = data.get("parent", "")
        client_invoices[nom] = [
            name for name in filenames if file_matches_person(name, nom.title(), parent)
        ]
    return render_template(
        "clients.html",
        page="clients",
        students=students,
        client_invoices=client_invoices,
    )


def client_form_fields(form):
    """Read and validate the client fields shared by both creation forms."""
    name = form.get("eleve", "").strip().lower()
    parent = form.get("parent", "").strip()
    address = form.get("adresse", "").strip()
    if not name:
        raise ValueError("Le nom de l’élève est obligatoire.")
    if len(name) > 200 or len(parent) > 200 or len(address) > 500:
        raise ValueError("Le nom, le contact ou l’adresse est trop long.")
    try:
        rate = float(form.get("tarif", ""))
    except ValueError:
        raise ValueError("Le tarif doit être un nombre.") from None
    if not math.isfinite(rate) or rate < 0:
        raise ValueError("Le tarif doit être un nombre positif ou nul.")
    return {"nom": name, "tarif": rate, "parent": parent, "adresse": address}


def client_name_conflicts(name, students, *, ignored=()):
    normalized_name = fold_name(name)
    return any(fold_name(key) == normalized_name for key in students if key not in ignored)


def save_client():
    try:
        details = client_form_fields(request.form)
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("clients"))
    eleve = details["nom"]
    original = request.form.get("original", "").strip()

    students = students_map()
    if client_name_conflicts(eleve, students, ignored=(eleve, original)):
        flash("Une autre fiche correspond déjà à ce nom (accents ignorés).", "warning")
        return redirect(url_for("clients"))
    if original and original in students and original != eleve:
        previous = db.session.get(Student, original, with_for_update=True, populate_existing=True)
        if previous is not None:
            reassign_event_clients(original, eleve)
            db.session.delete(previous)
            db.session.flush()
    row = db.session.get(Student, eleve)
    if row is None:
        row = Student(nom=eleve)
        db.session.add(row)
    row.tarif = details["tarif"]
    row.parent = details["parent"]
    row.adresse = details["adresse"]
    db.session.commit()
    flash("Fiche enregistrée.", "success")
    return redirect(url_for("clients"))


def delete_client():
    eleve = (request.form.get("eleve") or "").strip()
    students = students_map()
    if eleve not in students:
        folded = fold_name(eleve)
        matches = [key for key in students if key.lower() == eleve.lower() or fold_name(key) == folded]
        eleve = matches[0] if len(matches) == 1 else ""
    row = db.session.get(Student, eleve, with_for_update=True, populate_existing=True) if eleve else None
    if row is not None:
        reassign_event_clients(row.nom, None)
        db.session.delete(row)
        db.session.commit()
        flash("Fiche supprimée.", "success")
    return redirect(url_for("clients"))


def delete_file():
    filename = request.form.get("filename")
    if safe_filename(filename):
        document = db.session.get(InvoiceDocument, filename, with_for_update=True)
        if document is not None:
            was_invoice = document.filename.lower().endswith(".pdf")
            if was_invoice:
                try:
                    pdf_generator.ensure_invoice_counter()
                except pdf_generator.InvoiceNumberingError as exc:
                    db.session.rollback()
                    flash(str(exc), "warning")
                    return redirect_back(url_for("index"))
                correction = InvoiceCorrection.query.filter(or_(
                    InvoiceCorrection.original_filename == filename,
                    InvoiceCorrection.replacement_filename == filename,
                    InvoiceCorrection.credit_filename == filename,
                )).first()
                if correction is not None:
                    db.session.rollback()
                    flash("Ce PDF fait partie d’une correction et doit rester dans les archives.", "warning")
                    return redirect_back(url_for("index"))
            billed = db.session.get(InvoicedEvent, document.event_key) if document.event_key else None
            if billed is not None:
                db.session.delete(billed)
            if document.event_key:
                db.session.execute(delete(LegacyInvoiceMatch).where(
                    LegacyInvoiceMatch.legacy_key == document.event_key,
                ))
            db.session.execute(delete(InvoiceReview).where(InvoiceReview.filename == document.filename))
            db.session.execute(delete(IssuedLesson).where(IssuedLesson.filename == document.filename))
            db.session.delete(document)
            db.session.commit()
            if was_invoice and not pdf_generator.try_refresh_urssaf_recap():
                flash(pdf_generator.RECAP_FAILED, "warning")
            flash("Fichier supprimé.", "success")
    return redirect_back(url_for("index"))


def associate_invoice_client():
    creating = request.form.get("action") == "create"

    def reject(message, status=400):
        db.session.rollback()
        if creating:
            return {"error": message}, status
        flash(message, "warning")
        return redirect(url_for("index"))

    connection = current_connection()
    if not active_provider(connection):
        if creating:
            return reject("Connecte un agenda pour associer un client à ce cours.", 409)
        return redirect(url_for("calendar_settings.index"))
    revision = request.form.get("calendar_revision")
    if revision != connection.revision or not lock_calendar_revision(revision):
        return reject(CALENDAR_CHANGED, 409)

    key = request.form.get("event_key", "")
    student_db = students_map()
    preview_data, _, _ = get_preview_data(student_db)
    course = next((row for row in preview_data if row["event_key"] == key and row["can_associate"]), None)
    if course is None:
        return reject("Ce cours ne peut plus être associé. Recharge la liste des cours.", 409)

    if creating:
        try:
            details = client_form_fields(request.form)
        except ValueError as exc:
            return reject(str(exc))
        if client_name_conflicts(details["nom"], student_db):
            return reject("Une fiche correspond déjà à ce nom. Sélectionne-la dans la liste des clients.", 409)
        student = Student(**details)
    else:
        # This instance is single-user. Its database defines which clients can be selected.
        student_name = request.form.get("student_name", "")
        student = db.session.get(Student, student_name, with_for_update=True, populate_existing=True)
        if student is None:
            return reject("Cette fiche client n’existe plus. Choisis une autre fiche.", 409)

    assignment = db.session.get(EventClientAssignment, key)
    if assignment is None:
        assignment = EventClientAssignment(event_key=key)
        db.session.add(assignment)
    assignment.student_name = student.nom
    if creating:
        db.session.add(student)
    try:
        db.session.commit()
    except SQLAlchemyError:
        return reject("L’enregistrement a échoué. Vérifie la fiche et réessaie.", 409)

    destination = url_for("index", _anchor=course["anchor"])
    if creating:
        flash("Client créé et associé au cours.", "success")
        return {"redirect": destination}
    flash("Client associé au cours.", "success")
    return redirect(destination)


def flash_existing_invoice(keys):
    if not keys:
        return
    history = InvoiceHistory()
    invoice = next((history.links[key] for key in keys if key in history.links), None)
    if invoice:
        flash(invoice.filename, "existing_invoice")


def confirm_invoice_correction(event_key, case, amount_input, use_custom_amount):
    if case not in ("unpaid", "paid"):
        raise ValueError("Indique si la facture a déjà été réglée.")
    custom_amount = None
    if use_custom_amount:
        custom_amount = parse_corrected_amount(amount_input)
        if custom_amount is None:
            raise ValueError("Saisis le montant corrigé avant de valider.")

    revision = request.form.get("calendar_revision")
    if revision != current_connection().revision:
        raise CalendarError(CALENDAR_CHANGED)
    sync = sync_active_calendar()
    if sync.revision != revision:
        raise CalendarError(sync.notices[-1] if sync.notices else CALENDAR_CHANGED)
    if not lock_calendar_revision(revision):
        raise CalendarError(CALENDAR_CHANGED)

    filename = issue_correction(event_key, request.form.get("invoice_filename"), case, custom_amount=custom_amount)
    db.session.commit()
    return filename


def prepare_invoice_correction(event_key):
    case = request.form.get("case", "")
    decision = request.form.get("decision", "")
    amount_input = request.form.get("corrected_amount", "")
    use_custom_amount = request.form.get("use_custom_amount") == "1"
    error = None
    if decision == "no":
        return redirect(url_for("index", _anchor="issued-lesson-changes"))
    if decision == "yes":
        try:
            filename = confirm_invoice_correction(event_key, case, amount_input, use_custom_amount)
        except CalendarError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
            return redirect(url_for("index", _anchor="issued-lesson-changes"))
        except (ValueError, pdf_generator.InvoiceNumberingError, pdf_generator.InvoiceIssuerError) as exc:
            db.session.rollback()
            error = str(exc)
        except SQLAlchemyError:
            db.session.rollback()
            error = "La correction n’a pas pu être enregistrée. Réessaie."
        else:
            if not pdf_generator.try_refresh_urssaf_recap():
                flash(pdf_generator.RECAP_FAILED, "warning")
            flash(filename, "corrected_invoice")
            return redirect(url_for("index"))
    elif decision:
        abort(400)

    alert = next((alert for alert in lesson_alerts() if alert.event_key == event_key), None)
    if alert is None:
        abort(404)
    invoice = db.session.get(InvoiceDocument, alert.filename)
    if invoice is None:
        abort(404)
    original_amount = original_invoice_amount(invoice)
    proposed_amount = None if alert.cancelled else suggested_amount(
        invoice, alert.original, alert.current_seconds, original_amount,
    )
    if proposed_amount is None and decision == "yes" and not use_custom_amount:
        amount_input = ""
    if proposed_amount is not None and not use_custom_amount and not amount_input.strip():
        amount_input = format(proposed_amount, ".2f").replace(".", ",")
    can_confirm = (
        not alert.cancelled and alert.original.complete
        and cache_text(BILLING_SNAPSHOT_KEY) != UNAVAILABLE_SNAPSHOT
        and lesson_available_for_correction(event_key)
    )
    steps = []
    corrected_amount = Decimal("0") if alert.cancelled else None
    if request.method == "POST" and not decision:
        try:
            if case not in CORRECTION_CASES:
                raise ValueError("Choisis la situation de la facture.")
            if not alert.cancelled:
                corrected_amount = parse_corrected_amount(amount_input)
            steps = correction_steps(
                case, cancelled=alert.cancelled, original_amount=original_amount, corrected_amount=corrected_amount,
            )
        except ValueError as exc:
            error = str(exc)
    return render_template(
        "invoice_correction.html", page="factures", alert=alert, cases=CORRECTION_CASES, case=case,
        original_amount=original_amount, proposed_amount=proposed_amount,
        corrected_amount=corrected_amount, amount_input=amount_input,
        steps=steps, error=error, can_confirm=can_confirm, decision=decision, use_custom_amount=use_custom_amount,
        calendar_revision=current_connection().revision,
    )


def review_invoice():
    revision = request.form.get("calendar_revision")
    key = request.form.get("event_key", "")
    if revision != current_connection().revision or sync_active_calendar().revision != revision:
        flash(CALENDAR_CHANGED, "warning")
        flash_existing_invoice([key])
        return redirect(url_for("index"))
    if not lock_calendar_revision(revision):
        db.session.rollback()
        flash(CALENDAR_CHANGED, "warning")
        flash_existing_invoice([key])
        return redirect(url_for("index"))

    rows, _, _ = get_preview_data(students_map())
    row = next((row for row in rows if row["event_key"] == key), None)
    candidates = {invoice.filename: invoice for invoice in row["historical_candidates"]} if row else {}
    if not candidates or set(request.form.getlist("candidate_invoice")) != candidates.keys():
        db.session.rollback()
        flash("Les factures à vérifier ont changé. Vérifie la liste actualisée.", "warning")
        flash_existing_invoice([key])
        return redirect(url_for("index"))

    filename = request.form.get("link_invoice")
    if filename:
        candidate = candidates.get(filename)
        if not candidate or not candidate.linkable:
            db.session.rollback()
            flash("Cette facture ne peut plus être liée à ce cours.", "warning")
            return redirect(url_for("index"))
        db.session.add(InvoiceReview(event_key=key, filename=filename, linked=True))
        record_linked_lesson(row["occurrence"], filename)
    elif request.form.get("different") == "1":
        db.session.add_all(InvoiceReview(event_key=key, filename=name, linked=False) for name in candidates)
    else:
        abort(400)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        flash("La vérification n’a pas pu être enregistrée. Recharge la page et réessaie.", "warning")
        return redirect(url_for("index"))
    if filename:
        flash(filename, "existing_invoice")
        return redirect(url_for("index"))
    flash("Cours distinct confirmé. Vérifie le tarif avant de facturer.", "success")
    return redirect(url_for("index", _anchor=row["anchor"]))


def generate():
    connection = current_connection()
    if not active_provider(connection):
        return redirect(url_for("calendar_settings.index"))
    selected = request.form.getlist("event_ids")
    revision = request.form.get("calendar_revision")
    if revision != connection.revision:
        flash(CALENDAR_CHANGED, "warning")
        flash_existing_invoice(selected)
        return redirect(url_for("index"))
    if not selected:
        flash("Aucun événement sélectionné.", "warning")
        return redirect(url_for("index"))
    sync = sync_active_calendar()
    if sync.revision != revision:
        warnings = sync.notices
        if sync.revision is not None or not warnings:
            warnings = warnings + [CALENDAR_CHANGED]
        for warning in unique_notes(warnings):
            flash(warning, "warning")
        flash_existing_invoice(selected)
        return redirect(url_for("index"))
    result = pdf_generator.process_events(selected, calendar_revision=revision)
    if result["created"]:
        flash(f"{result['created']} facture(s) créée(s).", "success")
    else:
        flash("Aucune nouvelle facture créée.", "warning")
    if result["skipped"]:
        flash(f"{result['skipped']} cours déjà facturé(s), ignoré(s).", "warning")
        flash_existing_invoice(selected)
    if result["recap_failed"]:
        flash(pdf_generator.RECAP_FAILED, "warning")
    for warning in unique_notes(result["warnings"]):
        flash(warning, "warning")
    return redirect(url_for("index"))


def refresh_recap():
    if pdf_generator.try_refresh_urssaf_recap():
        flash("Récapitulatif URSSAF recalculé.", "success")
    else:
        flash(pdf_generator.RECAP_FAILED, "warning")
    return redirect(url_for("index"))


def download_zip():
    documents = InvoiceDocument.query.order_by(InvoiceDocument.filename).all()
    if not documents:
        flash("Aucun document à archiver.", "warning")
        return redirect(url_for("index"))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for document in documents:
            archive.writestr(document.filename, bytes(document.content))
    buffer.seek(0)
    return send_file(
        buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name="factures_export.zip",
    )


def view_file(filename):
    if not safe_filename(filename):
        abort(404)
    document = db.session.get(InvoiceDocument, filename)
    if document is None:
        abort(404)
    mimetype = "application/pdf" if filename.endswith(".pdf") else "text/plain"
    return send_file(
        io.BytesIO(bytes(document.content)),
        mimetype=mimetype,
        as_attachment=False,
        download_name=filename,
    )


def urssaf_totals():
    rows = pdf_generator.effective_invoices().all()
    totals = {}
    for row in rows:
        moment = pdf_generator.course_moment(row.filename, row.created_at)
        if moment is None:
            continue
        label = month_label(moment)
        amount = row.montant if row.montant is not None else pdf_generator.amount_in_pdf_bytes(row.content)
        totals[label] = totals.get(label, 0.0) + (amount or 0)
    return totals


class LocalRequestHandler(WSGIRequestHandler):
    """Keep query parameters, including OAuth authorization codes, out of access logs."""

    def log_request(self, code="-", size="-"):
        if not hasattr(self, "path"):
            return
        path = self.path
        try:
            self.path = path.partition("?")[0]
            super().log_request(code, size)
        finally:
            self.path = path


def create_profile_app(*, prefix="", mount="", workspace=None, database_override=None):
    profile = Flask(__name__)

    def env(key):
        return (os.environ.get(prefix + key) or "").strip()

    secret_key = os.environ.get(prefix + "SECRET_KEY") or ""
    profile.config.update(
        DEFAULT_APP_USERNAME="Jean-Michel Dusserre" if prefix else "Simon Granger",
        PROFILE_ENV_PREFIX=prefix,
        REQUIRE_INVOICE_ISSUER=bool(prefix),
        SECRET_KEY=secret_key or secrets.token_hex(32),
        CALENDAR_SECRET=os.environ.get(prefix + "CALENDAR_ENCRYPTION_SECRET") or secret_key,
        GOOGLE_CLIENT_ID=env("GOOGLE_CLIENT_ID"),
        GOOGLE_CLIENT_SECRET=env("GOOGLE_CLIENT_SECRET"),
        GOOGLE_REDIRECT_URI=env("GOOGLE_REDIRECT_URI"),
        GOOGLE_SIGN_IN_EMAIL=env("GOOGLE_SIGN_IN_EMAIL").casefold(),
        GOOGLE_SIGN_IN_REDIRECT_URI=(
            env("GOOGLE_SIGN_IN_REDIRECT_URI") or f"http://localhost:5001{mount}/login/google/callback"
        ),
        SESSION_COOKIE_NAME="agenda_jean_michel" if prefix else "session",
        SESSION_COOKIE_PATH=mount or "/",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SQLALCHEMY_DATABASE_URI=database_uri(database_override),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True, "hide_parameters": True},
    )
    db.init_app(profile)
    profile.register_blueprint(settings)
    profile.context_processor(inject_csrf)
    profile.before_request(require_login)
    profile.after_request(protect_sign_in_responses)
    profile.add_url_rule("/login", view_func=login, methods=["GET", "POST"])
    profile.add_url_rule("/login/google", view_func=google_login_start, methods=["POST"])
    profile.add_url_rule("/login/google/callback", view_func=google_login_callback)
    profile.add_url_rule("/logout", view_func=logout, methods=["POST"])
    profile.add_url_rule("/", view_func=index)
    profile.add_url_rule("/agenda", view_func=agenda)
    profile.add_url_rule("/clients", view_func=clients)
    profile.add_url_rule("/clients/save", view_func=save_client, methods=["POST"])
    profile.add_url_rule("/clients/delete", view_func=delete_client, methods=["POST"])
    profile.add_url_rule("/delete_file", view_func=delete_file, methods=["POST"])
    profile.add_url_rule("/invoices/associate-client", view_func=associate_invoice_client, methods=["POST"])
    profile.add_url_rule("/invoices/review", view_func=review_invoice, methods=["POST"])
    profile.add_url_rule("/invoices/correction/<event_key>", view_func=prepare_invoice_correction,
                         methods=["GET", "POST"])
    profile.add_url_rule("/generate", view_func=generate, methods=["POST"])
    profile.add_url_rule("/refresh_recap", view_func=refresh_recap, methods=["POST"])
    profile.add_url_rule("/download_zip", view_func=download_zip, methods=["POST"])
    profile.add_url_rule("/view/<filename>", view_func=view_file)
    with profile.app_context():
        if prefix and not (secret_key and (env("APP_PASSWORD") or google_sign_in.configured())):
            raise ValueError("The secondary workspace needs a persistent key and a sign-in method.")
        initialize_database(workspace=workspace, import_legacy=not prefix)
    return profile


def create_application():
    secondary_database = (os.environ.get(SECONDARY_PREFIX + "DATABASE_URL") or "").strip()
    primary = create_profile_app(workspace="primary" if secondary_database else None)
    if not secondary_database:
        return primary

    secondary_secret = os.environ.get(SECONDARY_PREFIX + "SECRET_KEY") or ""
    if secondary_secret == primary.config["SECRET_KEY"]:
        primary.logger.error("The secondary workspace needs a separate session key.")
        return primary

    try:
        secondary = create_profile_app(
            prefix=SECONDARY_PREFIX, mount=SECONDARY_PATH,
            workspace="jean-michel", database_override=secondary_database,
        )
    except ValueError:
        primary.logger.error("The secondary workspace configuration or database ownership is invalid.")
        return primary
    except SQLAlchemyError:
        primary.logger.error("The secondary workspace database could not be initialized.")
        return primary

    primary.config["PROFILE_LINK"] = {
        "url": f"{SECONDARY_PATH}/login",
        "name": os.environ.get(SECONDARY_PREFIX + "APP_USERNAME") or secondary.config["DEFAULT_APP_USERNAME"],
    }
    secondary.config["PROFILE_LINK"] = {
        "url": "/login",
        "name": os.environ.get("APP_USERNAME") or primary.config["DEFAULT_APP_USERNAME"],
    }
    primary.config["REQUIRE_INVOICE_ISSUER"] = True
    primary.wsgi_app = DispatcherMiddleware(primary.wsgi_app, {SECONDARY_PATH: secondary.wsgi_app})
    return primary


# Gunicorn continues to serve app:app, including any mounted workspace.
app = create_application()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False, request_handler=LocalRequestHandler)
