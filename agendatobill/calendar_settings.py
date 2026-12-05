"""Settings routes for connecting iCloud or authorizing Google Calendar."""

import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from sqlalchemy import delete, update
from sqlalchemy.exc import SQLAlchemyError

from agendatobill import google_calendar
from agendatobill.billing import CALENDAR_CHANGED
from agendatobill.calendar_sources import (
    PROVIDER_LABELS,
    activate_calendar,
    active_provider,
    current_connection,
    decrypt_credentials,
    encrypt_credentials,
    saved_credentials,
    saved_providers,
    secret_storage_ready,
)
from agendatobill.calendar_sync import CalendarError
from agendatobill.google_oauth import GoogleRequestError
from agendatobill.models import CalendarOAuthFlow, db


settings = Blueprint("calendar_settings", __name__, url_prefix="/settings/calendar")
FLOW_SESSION_KEY = "calendar_oauth_flow"
FLOW_LIFETIME = 15 * 60


def _settings_redirect():
    return redirect(url_for("calendar_settings.index"))


def _current_flow(phase):
    flow_id = session.get(FLOW_SESSION_KEY)
    flow = db.session.get(CalendarOAuthFlow, flow_id) if flow_id else None
    if flow and flow.phase == phase and flow.expires_at > time.time():
        return flow
    return None


def discard_google_flow():
    flow_id = session.pop(FLOW_SESSION_KEY, None)
    if flow_id:
        db.session.execute(delete(CalendarOAuthFlow).where(CalendarOAuthFlow.id == flow_id))


@settings.after_request
def protect_calendar_responses(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@settings.get("/")
def index():
    connection = current_connection()
    provider = active_provider(connection)
    available = saved_providers()
    google_name = None
    calendars = []
    try:
        if "google" in available:
            google_name = saved_credentials("google").get("calendar_name")
    except CalendarError as exc:
        flash(str(exc), "warning")
    try:
        flow = _current_flow("choose")
        if flow and flow.revision == connection.revision:
            calendars = decrypt_credentials(flow.payload)["calendars"]
    except CalendarError as exc:
        flash(str(exc), "warning")
    return render_template(
        "calendar_settings.html", page="settings", revision=connection.revision,
        provider=provider, provider_label=PROVIDER_LABELS.get(provider),
        available=available, google_name=google_name,
        calendars=calendars, google_configured=google_calendar.configured(),
        storage_ready=secret_storage_ready(),
    )


@settings.post("/activate/<provider>")
def activate_saved(provider):
    if provider not in PROVIDER_LABELS:
        abort(404)
    try:
        credentials = saved_credentials(provider)
    except CalendarError as exc:
        flash(str(exc), "warning")
        return _settings_redirect()
    return _activate(provider, credentials, request.form.get("calendar_revision", ""))


@settings.post("/icloud")
def connect_icloud():
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "").strip()
    if "@" not in email or len(email) > 254 or not password or len(password) > 256:
        flash("Renseigne ton adresse Apple et ton mot de passe pour application.", "warning")
        return _settings_redirect()

    return _activate(
        "icloud", {"email": email, "password": password}, request.form.get("calendar_revision", ""),
    )


@settings.post("/google/start")
def start_google():
    connection = current_connection()
    flow_id = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    try:
        url = google_calendar.authorization_url(flow_id, verifier)
        payload = encrypt_credentials({"verifier": verifier})
        discard_google_flow()
        now = int(time.time())
        db.session.execute(delete(CalendarOAuthFlow).where(CalendarOAuthFlow.expires_at <= now))
        db.session.add(CalendarOAuthFlow(
            id=flow_id, revision=connection.revision, phase="authorize",
            expires_at=now + FLOW_LIFETIME, payload=payload,
        ))
        db.session.commit()
    except CalendarError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return _settings_redirect()
    session[FLOW_SESSION_KEY] = flow_id
    return redirect(url)


@settings.get("/google/callback")
def google_callback():
    flow = _current_flow("authorize")
    state = request.args.get("state", "").encode()
    if flow is None or not secrets.compare_digest(state, flow.id.encode()):
        flash("Cette autorisation Google est invalide ou a expiré. Relance la connexion.", "warning")
        return _settings_redirect()

    # Claim the callback before making network requests so it can only be used once.
    flow_id, revision, payload = flow.id, flow.revision, flow.payload
    claimed = db.session.execute(
        update(CalendarOAuthFlow)
        .where(CalendarOAuthFlow.id == flow_id, CalendarOAuthFlow.phase == "authorize")
        .values(phase="exchange")
        .returning(CalendarOAuthFlow.id)
    ).scalar_one_or_none()
    db.session.commit()
    if claimed is None:
        return _settings_redirect()

    try:
        if current_connection().revision != revision:
            raise CalendarError(CALENDAR_CHANGED)
        code = request.args.get("code")
        if request.args.get("error") or not code:
            raise CalendarError("L’autorisation Google n’a pas été accordée.")
        credentials = google_calendar.exchange_code(code, decrypt_credentials(payload)["verifier"])
        calendars = google_calendar.list_calendars(credentials)
        if not calendars:
            raise CalendarError("Google ne propose aucun calendrier lisible pour ce compte.")
        db.session.execute(
            update(CalendarOAuthFlow)
            .where(CalendarOAuthFlow.id == flow_id, CalendarOAuthFlow.phase == "exchange")
            .values(phase="choose", payload=encrypt_credentials({
                "credentials": credentials, "calendars": calendars,
            }), expires_at=int(time.time()) + FLOW_LIFETIME)
        )
        db.session.commit()
    except (CalendarError, GoogleRequestError) as exc:
        db.session.rollback()
        discard_google_flow()
        db.session.commit()
        flash(str(exc), "warning")
    return _settings_redirect()


@settings.post("/google/select")
def select_google_calendar():
    flow = _current_flow("choose")
    if not flow:
        flash("La sélection a expiré. Reconnecte Google Agenda.", "warning")
        return _settings_redirect()
    try:
        payload = decrypt_credentials(flow.payload)
        selected_id = request.form.get("calendar_id")
        selected = next((item for item in payload["calendars"] if item["id"] == selected_id), None)
        if selected is None:
            raise CalendarError("Choisis un calendrier Google dans la liste.")
    except CalendarError as exc:
        flash(str(exc), "warning")
        return _settings_redirect()

    credentials = payload["credentials"]
    credentials.update(calendar_id=selected["id"], calendar_name=selected["name"])
    return _activate("google", credentials, flow.revision)


def _activate(provider, credentials, revision):
    try:
        if current_connection().revision != revision:
            raise CalendarError(CALENDAR_CHANGED)
        flow_id = session.get(FLOW_SESSION_KEY)
        if flow_id:
            flow = db.session.get(CalendarOAuthFlow, flow_id)
            if flow:
                # The candidate is removed only if activation can commit.
                db.session.delete(flow)
        notices = activate_calendar(provider, credentials, revision)
    except (CalendarError, GoogleRequestError) as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return _settings_redirect()
    except SQLAlchemyError:
        db.session.rollback()
        flash("La nouvelle source n’a pas pu être enregistrée. L’agenda actif a été conservé.", "warning")
        return _settings_redirect()
    session.pop(FLOW_SESSION_KEY, None)
    flash(f"{PROVIDER_LABELS[provider]} est maintenant actif.", "success")
    for notice in notices:
        flash(notice, "warning")
    return redirect(url_for("agenda"))
