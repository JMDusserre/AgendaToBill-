"""Flask entry point, request handlers and page data."""

import io
import os
import secrets
import zipfile
from datetime import timezone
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

import agendatobill.pdf_generator as pdf_generator
from agendatobill.billing import (
    PARIS,
    as_utc,
    duration_hours,
    event_key,
    file_matches_person,
    fold_name,
    match_student,
    parse_event_line,
    pre_selected,
)
from agendatobill.calendar_sync import fetch_icloud_events
from agendatobill.database import database_uri, initialize_database
from agendatobill.models import (
    RAW_EVENTS_KEY,
    InvoiceDocument,
    InvoicedEvent,
    Student,
    cache_text,
    db,
    invoiced_keys,
    load_agenda_events,
    students_map,
)
from agendatobill.paths import env_file

load_dotenv(env_file(), override=True)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SQLALCHEMY_DATABASE_URI=database_uri(),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
)
db.init_app(app)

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
    if request.endpoint in {"login", "static"}:
        return
    if not session.get("logged_in"):
        return redirect(url_for("login"))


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


def get_preview_data():
    """Build selectable rows from the cached events using the current student rates."""
    student_db = students_map()
    invoiced = invoiced_keys()
    preview_data = []
    warnings = []
    total_global = 0.0
    raw_events = cache_text(RAW_EVENTS_KEY)
    if raw_events is None:
        return [], "0.00", ["Aucun événement synchronisé."]
    lines = raw_events.strip().split("\n")

    for line in lines:
        if not line.strip():
            continue
        try:
            start, end, raw_name = parse_event_line(line)
        except ValueError as exc:
            warnings.append(str(exc))
            continue
        key = event_key(start, end, raw_name)
        if key in invoiced:
            continue
        duration = duration_hours(start, end)
        if duration <= 0:
            warnings.append(f"Durée invalide pour {raw_name}.")
            continue
        student_key, error = match_student(raw_name, student_db)
        billable = not error and "tarif" in student_db.get(student_key, {})
        note = ""
        if error:
            note = error
        elif not billable:
            note = f"Tarif manquant pour {student_key}."
        montant = duration * float(student_db[student_key]["tarif"]) if billable else None
        if montant is not None:
            total_global += montant
        preview_data.append({
            "event_key": key,
            "pre_selected": pre_selected(raw_name, student_db),
            "date": as_utc(start).astimezone(PARIS).strftime("%d/%m"),
            "nom": student_key.title() if billable else raw_name,
            "duree": f"{duration:.2f}",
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
            session["logged_in"] = True
            session["username"] = expected_username
            return redirect("/")
        flash("Nom ou mot de passe incorrect.")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET"])
def index():
    search_query = request.args.get("search", "").strip().lower()
    notices = []
    if not search_query:
        sync_error = fetch_icloud_events()
        if sync_error:
            notices.append(sync_error)
    preview_data, total, warnings = get_preview_data()
    notices.extend(warnings)
    return render_template(
        "invoices.html",
        page="factures",
        preview_data=preview_data,
        total=total,
        archives=list_archives_with_info(search_query),
        search_query=search_query,
        notices=unique_notes(notices),
    )


@app.route("/agenda", methods=["GET"])
def agenda():
    sync_error = fetch_icloud_events()
    notices = [sync_error] if sync_error else []
    return render_template(
        "agenda.html",
        page="agenda",
        agenda_events=load_agenda_events(),
        notices=notices,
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


@app.route("/clients/save", methods=["POST"])
def save_client():
    eleve = (request.form.get("eleve") or "").strip().lower()
    original = (request.form.get("original") or "").strip()
    parent = (request.form.get("parent") or "").strip()
    adresse = (request.form.get("adresse") or "").strip()
    if not eleve:
        flash("Le nom de l'élève est obligatoire.", "warning")
        return redirect("/clients")
    try:
        tarif = float(request.form.get("tarif") or "")
    except ValueError:
        flash("Le tarif doit être un nombre.", "warning")
        return redirect("/clients")
    if tarif < 0:
        flash("Le tarif ne peut pas être négatif.", "warning")
        return redirect("/clients")

    students = students_map()
    conflicts = [
        key for key in students
        if fold_name(key) == fold_name(eleve) and key not in {eleve, original}
    ]
    if conflicts:
        flash("Une autre fiche correspond déjà à ce nom (accents ignorés).", "warning")
        return redirect("/clients")
    if original and original in students and original != eleve:
        previous = db.session.get(Student, original)
        if previous is not None:
            db.session.delete(previous)
            db.session.flush()
    row = db.session.get(Student, eleve)
    if row is None:
        row = Student(nom=eleve)
        db.session.add(row)
    row.tarif = tarif
    row.parent = parent
    row.adresse = adresse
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
    row = db.session.get(Student, eleve) if eleve else None
    if row is not None:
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
            was_invoice = document.filename.endswith(".pdf")
            billed = db.session.get(InvoicedEvent, document.event_key) if document.event_key else None
            if billed is not None:
                db.session.delete(billed)
            db.session.delete(document)
            db.session.commit()
            if was_invoice:
                pdf_generator.refresh_urssaf_recap()
            flash("Fichier supprimé.", "success")
    return redirect_back("/")


@app.route("/generate", methods=["POST"])
def generate():
    selected = request.form.getlist("event_ids")
    if not selected:
        flash("Aucun événement sélectionné.", "warning")
        return redirect("/")
    result = pdf_generator.process_events(selected)
    if result["created"]:
        flash(f"{result['created']} facture(s) créée(s).", "success")
    else:
        flash("Aucune nouvelle facture créée.", "warning")
    if result["skipped"]:
        flash(f"{result['skipped']} cours déjà facturé(s), ignoré(s).", "warning")
    for warning in unique_notes(result["warnings"]):
        flash(warning, "warning")
    return redirect("/")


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
    pdf_generator.refresh_urssaf_recap()
    rows = InvoiceDocument.query.filter(InvoiceDocument.filename.endswith(".pdf")).all()
    totals = {}
    for row in rows:
        moment = pdf_generator.course_moment(row.filename, row.created_at)
        if moment is None:
            continue
        label = month_label(moment)
        totals[label] = totals.get(label, 0.0) + float(row.montant or 0)
    return totals


# Gunicorn imports app:app, so storage setup runs before it serves requests.
with app.app_context():
    initialize_database()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=False)
