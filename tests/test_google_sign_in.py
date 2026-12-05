import base64
import hashlib
import os
import runpy
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import crypt, jwt

from agendatobill.google_oauth import TOKEN_URL
from agendatobill.models import GoogleSignInFlow, GoogleSignInIdentity, SavedCalendar, db


class GoogleSignInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.signer = crypt.RSASigner.from_string(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ), key_id="test-key")
        cls.public_key = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database_uri = f"sqlite:///{root / 'test.sqlite3'}"
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENDA_ENV_FILE": str(root / ".env"),
            "AGENDA_DATABASE_URL": database_uri,
            "AGENDA_DATA_DIR": str(root / "data"),
            "AGENDA_INVOICE_DIR": str(root / "invoices"),
            "APP_USERNAME": "Test Admin",
            "APP_PASSWORD": "fake-local-password",
            "SECRET_KEY": "fake-test-session-secret",
            "CALENDAR_ENCRYPTION_SECRET": "",
            "ICLOUD_EMAIL": "",
            "ICLOUD_PASSWORD": "",
            "GOOGLE_CLIENT_ID": "test-client",
            "GOOGLE_CLIENT_SECRET": "fake-client-secret",
            "GOOGLE_SIGN_IN_EMAIL": "owner.test@gmail.com",
            "GOOGLE_SIGN_IN_REDIRECT_URI": "http://localhost:5001/login/google/callback",
        }))
        entry_point = Path(__file__).resolve().parents[1] / "app.py"
        self.app = runpy.run_path(str(entry_point))["app"]
        self.assertEqual(self.app.config["SQLALCHEMY_DATABASE_URI"], database_uri)
        with self.app.app_context():
            self.addCleanup(db.engine.dispose)
        self.client = self.app.test_client()
        self.token_request = self.enterContext(mock.patch("agendatobill.google_oauth.requests.request"))
        self.enterContext(mock.patch("google.oauth2.id_token._fetch_certs", return_value={"test-key": self.public_key}))

    def post(self, url, **data):
        with self.client.session_transaction() as session:
            csrf = session["csrf_token"]
        return self.client.post(url, data={"csrf_token": csrf, **data})

    def start_google_login(self):
        self.assertIn("Se connecter avec Google", self.client.get("/login").get_data(as_text=True))
        response = self.post("/login/google")
        self.assertEqual(response.status_code, 302)
        authorization = urlsplit(response.location)
        self.assertEqual(authorization.netloc, "accounts.google.com")
        query = {key: values[0] for key, values in parse_qs(authorization.query).items()}
        self.assertEqual(query["scope"].split(), ["openid", "email"])
        self.assertEqual(query["redirect_uri"], self.app.config["GOOGLE_SIGN_IN_REDIRECT_URI"])
        self.assertEqual(query["code_challenge_method"], "S256")
        return query

    def return_from_google(self, query, **claims):
        now = int(time.time())
        token = jwt.encode(self.signer, {
            "aud": "test-client", "iss": "https://accounts.google.com",
            "sub": "google-user-123", "email": "owner.test@gmail.com", "email_verified": True,
            "iat": now, "exp": now + 600, "nonce": query["nonce"],
            **claims,
        }).decode()
        self.token_request.return_value = SimpleNamespace(status_code=200, json=lambda: {"id_token": token})
        return self.client.get("/login/google/callback", query_string={"state": query["state"], "code": "test-code"})

    def test_google_sign_in_opens_the_existing_account_without_calendar_access(self):
        query = self.start_google_login()
        wrong_state = self.client.get("/login/google/callback", query_string={"state": "unrelated", "code": "test-code"})
        self.assertEqual(wrong_state.location, "/login")
        self.token_request.assert_not_called()

        response = self.return_from_google(query)
        self.assertEqual(response.location, "/settings/calendar/")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(self.token_request.call_args.args, ("POST", TOKEN_URL))
        exchange = self.token_request.call_args.kwargs["data"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange["code_verifier"].encode()).digest())
        self.assertEqual(challenge.decode().rstrip("="), query["code_challenge"])
        with self.client.session_transaction() as session:
            self.assertTrue(session["logged_in"])
            self.assertEqual(session["username"], "Test Admin")
            self.assertNotIn("google_sign_in_flow", session)
        with self.app.app_context():
            self.assertEqual(db.session.get(GoogleSignInIdentity, "owner.test@gmail.com").subject, "google-user-123")
            self.assertEqual(GoogleSignInFlow.query.count(), 0)
            self.assertEqual(SavedCalendar.query.count(), 0)

        self.return_from_google(query)
        self.assertEqual(self.token_request.call_count, 1)

    def test_invalid_claims_leave_the_user_signed_out(self):
        invalid_claims = (
            {"email": "someone.else@gmail.com"},
            {"email_verified": False},
            {"nonce": "unknown"},
            {"aud": "another-app"},
            {"iss": "https://wrong-issuer.example"},
            {"exp": 1},
        )
        for claims in invalid_claims:
            with self.subTest(claims=claims):
                response = self.return_from_google(self.start_google_login(), **claims)
                self.assertEqual(response.location, "/login")
                with self.client.session_transaction() as session:
                    self.assertNotIn("logged_in", session)
        with self.app.app_context():
            self.assertEqual(GoogleSignInIdentity.query.count(), 0)

    def test_a_different_subject_with_the_same_address_is_rejected(self):
        self.assertEqual(self.return_from_google(self.start_google_login()).location, "/settings/calendar/")
        self.post("/logout")
        response = self.return_from_google(self.start_google_login(), sub="different-google-user")
        self.assertEqual(response.location, "/login")
        with self.client.session_transaction() as session:
            self.assertNotIn("logged_in", session)
