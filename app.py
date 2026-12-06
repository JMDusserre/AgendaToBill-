"""Flask entry point, request handlers and page data."""

import io
import math
import os
import secrets
import zipfile
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlparse

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.serving import WSGIRequestHandler

import agendatobill.pdf_generator as pdf_generator
from agendatobill import google_sign_in
from agendatobill.billing import (
    CALENDAR_CHANGED,
    PARIS,
    as_utc,
    display_name,
    duration_hours,
    file_matches_person,
    fold_name,
    match_invoice_client,
    parse_billing_event,
    pre_selected,
    suggested_client_name,
)
from agendatobill.calendar_settings import FLOW_SESSION_KEY, discard_google_flow, settings
from agendatobill.calendar_sources import (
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
from agendatobill.invoice_review import MISSING_ARCHIVE, REVIEW_REQUIRED, InvoiceHistory
from agendatobill.models import (
    BILLING_SNAPSHOT_KEY,
    RAW_EVENTS_KEY,
    EventClientAssignment,
    InvoiceDocument,
    InvoiceReview,
    InvoicedEvent,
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

load_dotenv(env_file(), override=True)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY"),
    CALENDAR_SECRET=os.environ.get("CALENDAR_ENCRYPTION_SECRET") or os.environ.get("SECRET_KEY"),
    GOOGLE_CLIENT_ID=(os.environ.get("GOOGLE_CLIENT_ID") or "").strip(),
    GOOGLE_CLIENT_SECRET=(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip(),
    GOOGLE_REDIRECT_URI=(os.environ.get("GOOGLE_REDIRECT_URI") or "").strip(),
    GOOGLE_SIGN_IN_EMAIL=(os.environ.get("GOOGLE_SIGN_IN_EMAIL") or "").strip().casefold(),
    GOOGLE_SIGN_IN_REDIRECT_URI=(
        os.environ.get("GOOGLE_SIGN_IN_REDIRECT_URI") or "http://localhost:5001/login/google/callback"
    ).strip(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SQLALCHEMY_DATABASE_URI=database_uri(),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True, "hide_parameters": True},
)
db.init_app(app)
app.register_blueprint(settings)
SIGN_IN_ENDPOINTS = {"login", "google_login_start", "google_login_callback"}

if not app.config["SECRET_KEY"]:
    app.config["SECRET_KEY"] = secrets.token_hex(32)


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


@app.context_processor
def inject_csrf():
    return {"csrf_token": csrf_token()}


def app_credentials():
    load_dotenv(env_file(), override=True)
    username = (os.environ.get("APP_USERNAME") or "Simon Granger").strip()
    password = (os.environ.get("APP_PASSWORD") or "").strip()
    return username, password


def same_text(given, expected, ignore_case=False):
    given = (given or "").strip()
    expected = (expected or "").strip()
    if ignore_case:
        given = given.casefold()
        expected = expected.casefold()
    if not expected or len(given) != len(expected):
        return False
    return secrets.compare_digest(given, expected)


@app.before_request
def require_login():
    if request.method == "POST":
        validate_csrf()
    if request.endpoint in SIGN_IN_ENDPOINTS or request.endpoint == "static":
        return
    if not session.get("logged_in"):
        return redirect(url_for("login"))


@app.after_request
def protect_sign_in_responses(response):
    if request.endpoint in SIGN_IN_ENDPOINTS:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


def safe_filename(filename):
    return bool(filename) and os.path.basename(filename) == filename and not filename.startswith(".")


def redirect_back(fallback):
    parsed = urlparse(request.referrer or "")
    if parsed.netloc == request.host and parsed.path.startswith("/") and not parsed.path.startswith("//"):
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


def get_preview_data(student_db, history=None):
    """Build selectable rows from the cached events using the current student rates."""
    assignments = {row.event_key: row for row in EventClientAssignment.query.all()}
    invoiced = invoiced_keys()
    preview_data = []
    warnings = []
    total_global = 0.0
    raw_events = cache_text(RAW_EVENTS_KEY)
    if raw_events is None:
        return [], "0.00", ["Aucun événement synchronisé."]
    if history is None:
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
        billable = rate is not None and not review_required
        if student_key is not None and rate is None:
            note = f"Tarif manquant pour {student_key}."
        montant = duration * rate if billable else None
        if montant is not None:
            total_global += montant
        preview_data.append({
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
            "date": as_utc(start).astimezone(PARIS).strftime("%d/%m"),
            "lesson_time": as_utc(start).astimezone(PARIS).strftime("%d/%m/%Y à %H:%M"),
            "nom": display_name(student_key) if student_key is not None else raw_name,
            "duree": f"{duration:.2f}",
            "rate": f"{rate:.2f}" if billable else None,
            "montant": f"{montant:.2f}" if montant is not None else "—",
            "note": note,
        })
    return preview_data, f"{total_global:.2f}", unique_notes(warnings)


FRENCH_MONTHS = [
    "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
    "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
]


def month_label(moment):
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(PARIS)
    return f"{FRENCH_MONTHS[moment.month - 1]} {moment.year}"


def list_archives_with_info(search_query=""):
    documents = InvoiceDocument.query.order_by(InvoiceDocument.created_at.desc()).all()
    if search_query:
        documents = [doc for doc in documents if search_query in doc.filename.lower()]

    students = students_map()
    groups = []
    by_month = {}

    for document in documents:
        filename = document.filename
        if filename.endswith(".pdf"):
            label = month_label(pdf_generator.course_moment(filename, document.created_at))
        else:
            label = month_label(document.created_at)
        if label not in by_month:
            group = {"month": label, "files": []}
            by_month[label] = group
            groups.append(group)

        student_display = ""
        if filename.endswith(".txt"):
            student_display = "URSSAF"
        else:
            for nom, data in students.items():
                parent = data.get("parent", "").strip()
                student_name = nom.title()
                client_name = parent if parent else student_name
                if file_matches_person(filename, client_name):
                    student_display = student_name
                    break

        by_month[label]["files"].append({
            "filename": filename,
            "student": student_display,
        })

    totals = urssaf_totals()
    for group in groups:
        group["urssaf"] = f"{totals.get(group['month'], 0.0):.2f}"

    return groups


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        expected_username, expected_password = app_credentials()
        username_ok = same_text(request.form.get("username", ""), expected_username, ignore_case=True)
        password_ok = same_text(request.form.get("password", ""), expected_password)
        if username_ok and password_ok:
            return _complete_sign_in(expected_username)
        flash("Nom ou mot de passe incorrect.")
    return render_template("login.html", google_sign_in_ready=google_sign_in.configured())


@app.post("/login/google")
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


@app.get("/login/google/callback")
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


@app.route("/logout", methods=["POST"])
def logout():
    _clear_session()
    return redirect(url_for("login"))


@app.route("/", methods=["GET"])
def index():
    search_query = request.args.get("search", "").strip().lower()
    if not search_query:
        sync = sync_active_calendar()
    elif cache_text(BILLING_SNAPSHOT_KEY) == UNAVAILABLE_SNAPSHOT:
        sync = CalendarSyncResult([STALE_AGENDA])
    else:
        sync = CalendarSyncResult([], current_connection().revision)
    connection = current_connection()
    student_db = {}
    already_issued = []
    if sync.revision == connection.revision and active_provider(connection):
        student_db = students_map()
        history = InvoiceHistory()
        preview_data, total, warnings = get_preview_data(student_db, history)
        for event in load_agenda_events():
            invoice = history.links.get(event.get("event_key"))
            if invoice:
                date = as_utc(datetime.fromisoformat(event["iso_start"])).astimezone(PARIS)
                already_issued.append((event["summary"], date.strftime("%d/%m/%Y à %H:%M"), invoice))
    else:
        preview_data, total, warnings = [], "0.00", []
    return render_template(
        "invoices.html",
        page="factures",
        preview_data=preview_data,
        already_issued=already_issued,
        total=total,
        archives=list_archives_with_info(search_query),
        search_query=search_query,
        calendar_revision=connection.revision,
        students=student_db,
        show_client_picker=any(row["can_associate"] for row in preview_data),
        notices=unique_notes(sync.notices + warnings),
    )


@app.route("/agenda", methods=["GET"])
def agenda():
    if not active_provider(current_connection()):
        return redirect(url_for("calendar_settings.index"))
    sync = sync_active_calendar()
    return render_template(
        "agenda.html",
        page="agenda",
        agenda_events=load_agenda_events(),
        notices=sync.notices,
    )


@app.route("/clients", methods=["GET"])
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


@app.route("/clients/save", methods=["POST"])
def save_client():
    try:
        details = client_form_fields(request.form)
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect("/clients")
    eleve = details["nom"]
    original = request.form.get("original", "").strip()

    students = students_map()
    if client_name_conflicts(eleve, students, ignored=(eleve, original)):
        flash("Une autre fiche correspond déjà à ce nom (accents ignorés).", "warning")
        return redirect("/clients")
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
    return redirect("/clients")


@app.route("/clients/delete", methods=["POST"])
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
    return redirect("/clients")


@app.route("/delete_file", methods=["POST"])
def delete_file():
    filename = request.form.get("filename")
    if safe_filename(filename):
        document = db.session.get(InvoiceDocument, filename)
        if document is not None:
            was_invoice = document.filename.lower().endswith(".pdf")
            if was_invoice:
                try:
                    pdf_generator.ensure_invoice_counter()
                except pdf_generator.InvoiceNumberingError as exc:
                    db.session.rollback()
                    flash(str(exc), "warning")
                    return redirect_back("/")
            billed = db.session.get(InvoicedEvent, document.event_key) if document.event_key else None
            if billed is not None:
                db.session.delete(billed)
            if document.event_key:
                db.session.execute(delete(LegacyInvoiceMatch).where(
                    LegacyInvoiceMatch.legacy_key == document.event_key,
                ))
            db.session.execute(delete(InvoiceReview).where(InvoiceReview.filename == document.filename))
            db.session.delete(document)
            db.session.commit()
            if was_invoice and not pdf_generator.try_refresh_urssaf_recap():
                flash(pdf_generator.RECAP_FAILED, "warning")
            flash("Fichier supprimé.", "success")
    return redirect_back("/")


@app.post("/invoices/associate-client")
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


@app.post("/invoices/review")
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

    history = InvoiceHistory()
    rows, _, _ = get_preview_data(students_map(), history)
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


@app.route("/generate", methods=["POST"])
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
        return redirect("/")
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
    return redirect("/")


@app.post("/refresh_recap")
def refresh_recap():
    if pdf_generator.try_refresh_urssaf_recap():
        flash("Récapitulatif URSSAF recalculé.", "success")
    else:
        flash(pdf_generator.RECAP_FAILED, "warning")
    return redirect(url_for("index"))


@app.route("/download_zip", methods=["POST"])
def download_zip():
    documents = InvoiceDocument.query.order_by(InvoiceDocument.filename).all()
    if not documents:
        flash("Aucun document à archiver.", "warning")
        return redirect("/")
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


@app.route("/view/<filename>")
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
    rows = InvoiceDocument.query.filter(InvoiceDocument.filename.endswith(".pdf")).all()
    totals = {}
    for row in rows:
        moment = pdf_generator.course_moment(row.filename, row.created_at)
        if moment is None:
            continue
        label = month_label(moment)
        amount = row.montant if row.montant is not None else pdf_generator.amount_in_pdf_bytes(row.content)
        totals[label] = totals.get(label, 0.0) + (amount or 0)
    return totals


# Gunicorn imports app:app, so storage setup runs before it serves requests.
with app.app_context():
    initialize_database()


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


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False, request_handler=LocalRequestHandler)
