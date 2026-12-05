"""Authenticate the configured local user through Google OpenID Connect."""

import secrets
import time
from functools import partial

from flask import current_app, session
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.id_token import verify_oauth2_token
from requests import Session
from sqlalchemy import delete, text

from agendatobill import google_oauth
from agendatobill.calendar_sources import decrypt_credentials, encrypt_credentials, secret_storage_ready
from agendatobill.models import GoogleSignInFlow, GoogleSignInIdentity, db


FLOW_SESSION_KEY = "google_sign_in_flow"
FLOW_LIFETIME = 10 * 60
SIGN_IN_FAILED = "Connexion Google refusée. Utilise le compte Google autorisé dans les réglages du serveur."


class GoogleSignInError(Exception):
    """A sign-in failure that is safe to show to the user."""


def configured():
    return (
        bool(current_app.config["GOOGLE_SIGN_IN_EMAIL"])
        and secret_storage_ready()
        and google_oauth.oauth_configured(current_app.config["GOOGLE_SIGN_IN_REDIRECT_URI"])
    )


def discard_flow():
    state = session.pop(FLOW_SESSION_KEY, None)
    if state:
        db.session.execute(delete(GoogleSignInFlow).where(GoogleSignInFlow.state == state))


def start():
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe(32)
    now = int(time.time())

    discard_flow()
    db.session.execute(delete(GoogleSignInFlow).where(GoogleSignInFlow.expires_at <= now))
    db.session.add(GoogleSignInFlow(
        state=state,
        expires_at=now + FLOW_LIFETIME,
        payload=encrypt_credentials({"verifier": verifier, "nonce": nonce}),
    ))
    db.session.commit()
    session[FLOW_SESSION_KEY] = state
    return google_oauth.authorization_url(
        current_app.config["GOOGLE_SIGN_IN_REDIRECT_URI"], ("openid", "email"), state, verifier,
        nonce=nonce, login_hint=current_app.config["GOOGLE_SIGN_IN_EMAIL"],
    )


def _consume_flow(state):
    expected = session.get(FLOW_SESSION_KEY, "")
    if not expected or not secrets.compare_digest(state.encode(), expected.encode()):
        raise GoogleSignInError("Cette connexion Google est invalide ou a expiré. Réessaie depuis la page de connexion.")

    # Consume the nonce and verifier before exchanging the code, even across concurrent requests.
    session.pop(FLOW_SESSION_KEY)
    payload = db.session.execute(
        delete(GoogleSignInFlow)
        .where(GoogleSignInFlow.state == expected, GoogleSignInFlow.expires_at > time.time())
        .returning(GoogleSignInFlow.payload)
    ).scalar_one_or_none()
    db.session.commit()
    if payload is None:
        raise GoogleSignInError("Cette connexion Google a expiré. Réessaie depuis la page de connexion.")
    return decrypt_credentials(payload)


def _verify_claims(claims, nonce):
    email = claims.get("email")
    email = email.casefold() if isinstance(email, str) else ""
    domain = email.rpartition("@")[2]
    hosted_domain = claims.get("hd")
    hosted_domain = hosted_domain.casefold() if isinstance(hosted_domain, str) else ""
    subject = claims.get("sub")
    if (
        claims.get("nonce") != nonce
        or claims.get("email_verified") is not True
        or email != current_app.config["GOOGLE_SIGN_IN_EMAIL"]
        or not domain
        or (domain != "gmail.com" and domain != hosted_domain)
        or not isinstance(subject, str)
        or not subject
        or len(subject) > 255
    ):
        raise GoogleSignInError(SIGN_IN_FAILED)
    return subject


def complete(state, code):
    flow = _consume_flow(state)
    if not code:
        raise GoogleSignInError("La connexion Google n’a pas été autorisée.")
    tokens = google_oauth.token_response(
        failure="L’autorisation Google a échoué. Réessaie depuis la page de connexion.",
        grant_type="authorization_code",
        code=code,
        code_verifier=flow["verifier"],
        redirect_uri=current_app.config["GOOGLE_SIGN_IN_REDIRECT_URI"],
    )
    try:
        id_token = tokens["id_token"]
        if not isinstance(id_token, str) or not id_token:
            raise ValueError
        with Session() as transport:
            claims = verify_oauth2_token(
                id_token, partial(Request(session=transport), timeout=15),
                audience=current_app.config["GOOGLE_CLIENT_ID"],
            )
    except (KeyError, ValueError, GoogleAuthError):
        raise GoogleSignInError(SIGN_IN_FAILED) from None

    subject = _verify_claims(claims, flow["nonce"])
    email = current_app.config["GOOGLE_SIGN_IN_EMAIL"]
    # Pin the first verified Google subject rather than relying on the address on later sign-ins.
    db.session.execute(text(
        "INSERT INTO google_sign_in_identity (email, subject) VALUES (:email, :subject) "
        "ON CONFLICT (email) DO NOTHING"
    ), {"email": email, "subject": subject})
    if db.session.get(GoogleSignInIdentity, email).subject != subject:
        db.session.rollback()
        raise GoogleSignInError(SIGN_IN_FAILED)
    db.session.commit()
