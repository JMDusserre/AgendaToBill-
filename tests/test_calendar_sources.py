import base64
import hashlib
import os
import runpy
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from agendatobill import google_calendar, google_oauth
from agendatobill.billing import event_key
from agendatobill.calendar_sources import current_connection, decrypt_credentials, encrypt_credentials
from agendatobill.models import (
    AGENDA_EVENTS_KEY,
    RAW_EVENTS_KEY,
    CalendarOAuthFlow,
    InvoiceCounter,
    InvoiceDocument,
    InvoicedEvent,
    SavedCalendar,
    Student,
    cache_text,
    db,
)


class CalendarSourceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database_uri = f"sqlite:///{root / 'test.sqlite3'}"
        self.enterContext(mock.patch("agendatobill.paths.ROOT", root))
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENDA_ENV_FILE": str(root / ".env"),
            "AGENDA_DATABASE_URL": database_uri,
            "AGENDA_DATA_DIR": str(root / "data"),
            "AGENDA_INVOICE_DIR": str(root / "invoices"),
            "APP_USERNAME": "Test Admin",
            "APP_PASSWORD": "fake-local-login",
            "SECRET_KEY": "fake-test-session-secret",
            "CALENDAR_ENCRYPTION_SECRET": "",
            "STARTING_INVOICE_NUMBER": "1",
            "SYNC_START_DATE": "",
            "ICLOUD_EMAIL": "",
            "ICLOUD_PASSWORD": "",
            "GOOGLE_CLIENT_ID": "fake-client-id",
            "GOOGLE_CLIENT_SECRET": "fake-client-secret",
            "GOOGLE_REDIRECT_URI": "http://localhost:5001/settings/calendar/google/callback",
        }))

        entry_point = Path(__file__).resolve().parents[1] / "app.py"
        application = runpy.run_path(str(entry_point))
        self.app = application["app"]
        self.request_handler = application["LocalRequestHandler"]
        self.assertEqual(self.app.config["SQLALCHEMY_DATABASE_URI"], database_uri)
        with self.app.app_context():
            self.addCleanup(db.engine.dispose)
            db.session.add(Student(nom="camille martin", tarif=40))
            db.session.commit()

        self.apple_title = "Cours Camille Martin"
        self.google_title = "Cours sur Google"
        self.start = (datetime.now(timezone.utc) - timedelta(days=2)).replace(microsecond=0)
        self.end = self.start + timedelta(hours=1)
        self.apple_key = event_key(self.start, self.end, self.apple_title)
        self.fail_google_events = False
        self.apple_password = "fake-apple-app-password"
        self.access_token = "fake-google-access-token"
        self.refresh_token = "fake-google-refresh-token"
        self.http = self.enterContext(mock.patch(
            "agendatobill.google_oauth.requests.request", side_effect=self.google_request,
        ))
        self.caldav = self.enterContext(mock.patch("agendatobill.calendar_sync.caldav.DAVClient"))
        caldav_client = self.caldav.return_value.__enter__.return_value
        calendar = mock.Mock()
        calendar.search.return_value = [SimpleNamespace(vobject_instance=SimpleNamespace(
            vevent=SimpleNamespace(
                summary=SimpleNamespace(value=self.apple_title),
                dtstart=SimpleNamespace(value=self.start),
                dtend=SimpleNamespace(value=self.end),
            ),
        ))]
        caldav_client.principal.return_value.calendars.return_value = [calendar]

        self.client = self.app.test_client()
        self.login_redirect = self.login()

    def login(self):
        self.assertEqual(self.client.get("/login").status_code, 200)
        return self.post("/login", username="Test Admin", password="fake-local-login")

    def post(self, url, **data):
        with self.client.session_transaction() as session:
            token = session["csrf_token"]
        return self.client.post(url, data={"csrf_token": token, **data})

    def revision(self):
        with self.app.app_context():
            return current_connection().revision

    def google_request(self, method, url, **kwargs):
        if method == "POST":
            self.assertEqual(url, google_oauth.TOKEN_URL)
            self.assertEqual(kwargs["data"]["client_secret"], "fake-client-secret")
            grant = kwargs["data"]["grant_type"]
            if grant == "authorization_code":
                self.assertEqual(kwargs["data"]["code"], "fake-authorization-code")
                self.assertEqual(kwargs["data"]["redirect_uri"], self.app.config["GOOGLE_REDIRECT_URI"])
                reply = {"access_token": self.access_token, "refresh_token": self.refresh_token, "expires_in": 3600}
            else:
                self.assertEqual(grant, "refresh_token")
                self.assertEqual(kwargs["data"]["refresh_token"], self.refresh_token)
                reply = {"access_token": "fake-renewed-access-token", "expires_in": 3600}
        else:
            self.assertEqual(method, "GET")
            self.assertIn(kwargs["headers"]["Authorization"], {
                f"Bearer {self.access_token}", "Bearer fake-renewed-access-token",
            })
            if url.endswith("/users/me/calendarList"):
                self.assertEqual(kwargs["params"]["minAccessRole"], "reader")
                if not kwargs["params"].get("pageToken"):
                    reply = {"items": [{"id": "other", "summary": "Autre agenda"}], "nextPageToken": "next"}
                else:
                    reply = {"items": [{"id": "test/calendar", "summary": "AgendaToBill – Test"}]}
            elif url.endswith("/calendars/test%2Fcalendar/events"):
                if self.fail_google_events:
                    return SimpleNamespace(status_code=401)
                self.assertEqual(kwargs["params"]["singleEvents"], "true")
                self.assertEqual(kwargs["params"]["showDeleted"], "false")
                reply = {"items": [{
                    "summary": self.google_title, "start": {"dateTime": self.start.isoformat()},
                    "end": {"dateTime": self.end.isoformat()},
                }, {
                    "summary": "Journée entière", "start": {"date": "2026-11-15"}, "end": {"date": "2026-11-16"},
                }, {
                    "summary": "Annulé", "status": "cancelled", "start": {"dateTime": self.start.isoformat()},
                    "end": {"dateTime": self.end.isoformat()},
                }]}
            else:
                self.fail(f"Unexpected Google API endpoint: {url}")
        return SimpleNamespace(status_code=200, json=lambda: reply)

    def connect_apple(self):
        return self.post(
            "/settings/calendar/icloud", email="apple@example.invalid",
            password=self.apple_password, calendar_revision=self.revision(),
        )

    def activate_saved(self, provider):
        return self.post(f"/settings/calendar/activate/{provider}", calendar_revision=self.revision())

    def authorize_google(self):
        started = self.post("/settings/calendar/google/start")
        self.assertEqual(started.status_code, 302)
        authorization = urlsplit(started.location)
        self.assertEqual(authorization.netloc, "accounts.google.com")
        query = parse_qs(authorization.query)
        self.assertEqual(set(query["scope"][0].split()), set(google_calendar.SCOPES))
        self.assertEqual(query["code_challenge_method"], ["S256"])
        state = query["state"][0]
        callback = "/settings/calendar/google/callback"
        self.client.get(callback, query_string={"state": "wrong-state", "code": "fake-authorization-code"})
        self.http.assert_not_called()
        returned = self.client.get(callback, query_string={"state": state, "code": "fake-authorization-code"})
        self.assertEqual(returned.location, "/settings/calendar/")
        self.assertEqual(returned.headers["Referrer-Policy"], "no-referrer")
        verifier = self.http.call_args_list[0].kwargs["data"]["code_verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(query["code_challenge"], [challenge])
        call_count = self.http.call_count
        self.client.get(callback, query_string={"state": state, "code": "fake-authorization-code"})
        self.assertEqual(self.http.call_count, call_count)
        page = self.client.get(returned.location)
        self.assertIn("AgendaToBill – Test", page.get_data(as_text=True))
        self.assertNotIn(self.access_token, page.get_data(as_text=True))
        with self.app.app_context():
            pending = db.session.get(CalendarOAuthFlow, state)
            self.assertNotIn(self.refresh_token.encode(), pending.payload)

    def test_onboarding_and_legacy_icloud_login(self):
        self.assertEqual(self.login_redirect.location, "/settings/calendar/")
        choice = self.client.get(self.login_redirect.location)
        self.assertIn("Connecter mon agenda", choice.get_data(as_text=True))
        self.assertIn("Apple iCloud", choice.get_data(as_text=True))
        self.assertIn("Google Agenda", choice.get_data(as_text=True))
        with mock.patch.dict(os.environ, {
            "ICLOUD_EMAIL": "legacy@example.invalid", "ICLOUD_PASSWORD": "fake-legacy-password",
        }):
            self.assertEqual(self.login().location, "/")
            self.assertIn(self.apple_title, self.client.get("/agenda").get_data(as_text=True))
            self.assertEqual(self.caldav.call_args.kwargs["username"], "legacy@example.invalid")
        with self.app.app_context():
            self.assertIsNone(current_connection().provider)

    def test_round_trip_preserves_invoices_and_rejects_stale_selections(self):
        self.assertEqual(self.connect_apple().location, "/agenda")
        apple_revision = self.revision()
        invoices = self.client.get("/").get_data(as_text=True)
        self.assertIn(f'name="calendar_revision" value="{apple_revision}"', invoices)
        self.post("/generate", event_ids=self.apple_key, calendar_revision=apple_revision)
        with self.app.app_context():
            invoice = InvoiceDocument.query.filter_by(event_key=self.apple_key).one()
            original = (invoice.filename, bytes(invoice.content), invoice.invoice_number)
            self.assertNotIn(self.apple_password.encode(), db.session.get(SavedCalendar, "icloud").credentials)
            apple_cache = (cache_text(RAW_EVENTS_KEY), cache_text(AGENDA_EVENTS_KEY))

        self.authorize_google()
        self.fail_google_events = True
        failed = self.post("/settings/calendar/google/select", calendar_id="test/calendar")
        self.assertEqual(failed.location, "/settings/calendar/")
        self.assertEqual(self.revision(), apple_revision)
        with self.app.app_context():
            self.assertEqual((cache_text(RAW_EVENTS_KEY), cache_text(AGENDA_EVENTS_KEY)), apple_cache)
        self.assertIn(self.apple_title, self.client.get("/agenda").get_data(as_text=True))

        self.fail_google_events = False
        changed = self.post("/settings/calendar/google/select", calendar_id="test/calendar")
        self.assertEqual(changed.location, "/agenda")
        google_revision = self.revision()
        self.assertNotEqual(google_revision, apple_revision)
        agenda = self.client.get(changed.location).get_data(as_text=True)
        self.assertIn(self.google_title, agenda)
        self.assertNotIn(self.apple_title, agenda)
        self.assertNotIn("Journée entière", agenda)
        self.assertNotIn("Annulé", agenda)
        google_key = event_key(self.start, self.end, self.google_title)
        stale = self.post("/generate", event_ids=google_key, calendar_revision=apple_revision)
        page = self.client.get(stale.location).get_data(as_text=True)
        self.assertIn("La source de l’agenda a changé", page)

        # A failed switch back leaves Google and its snapshot active.
        self.caldav.side_effect = OSError(self.apple_password)
        failed_apple = self.connect_apple()
        self.assertEqual(self.revision(), google_revision)
        self.assertNotIn(self.apple_password, self.client.get(failed_apple.location).get_data(as_text=True))
        self.caldav.side_effect = None

        self.assertEqual(self.activate_saved("icloud").location, "/agenda")
        new_revision = self.revision()
        self.assertNotEqual(new_revision, apple_revision)
        self.assertIn(self.apple_title, self.client.get("/agenda").get_data(as_text=True))
        self.assertNotIn('name="event_ids"', self.client.get("/").get_data(as_text=True))
        self.post("/generate", event_ids=self.apple_key, calendar_revision=new_revision)
        with self.app.app_context():
            self.assertEqual(cache_text(RAW_EVENTS_KEY), "")
            self.assertEqual(current_connection().provider, "icloud")
            self.assertEqual(InvoicedEvent.query.count(), 1)
            self.assertIsNotNone(db.session.get(InvoicedEvent, self.apple_key))
            self.assertEqual(Student.query.count(), 1)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, original[2])
            invoice = InvoiceDocument.query.filter_by(event_key=self.apple_key).one()
            self.assertEqual((invoice.filename, bytes(invoice.content), invoice.invoice_number), original)
            self.assertEqual(CalendarOAuthFlow.query.count(), 0)

    def test_google_apple_google_switches_saved_accounts_without_reauthorizing(self):
        self.assertEqual(self.connect_apple().location, "/agenda")
        self.authorize_google()
        self.assertEqual(self.post("/settings/calendar/google/select", calendar_id="test/calendar").location, "/agenda")
        google_revision = self.revision()
        google_key = event_key(self.start, self.end, self.google_title)
        with self.app.app_context():
            db.session.add(Student(nom="sur google", tarif=45))
            db.session.commit()
        self.post("/generate", event_ids=google_key, calendar_revision=google_revision)
        with self.app.app_context():
            invoice = InvoiceDocument.query.filter_by(event_key=google_key).one()
            original = (invoice.filename, bytes(invoice.content), invoice.invoice_number)
            google_connection = db.session.get(SavedCalendar, "google").credentials

        page = self.client.get("/settings/calendar/").get_data(as_text=True)
        self.assertIn("Activer Apple iCloud", page)
        self.assertEqual(self.activate_saved("icloud").location, "/agenda")
        apple_revision = self.revision()
        agenda = self.client.get("/agenda").get_data(as_text=True)
        self.assertIn(self.apple_title, agenda)
        self.assertNotIn(self.google_title, agenda)
        self.assertEqual(self.caldav.call_args.kwargs["password"], self.apple_password)
        with self.app.app_context():
            self.assertIn(self.apple_title, cache_text(RAW_EVENTS_KEY))
            self.assertEqual(db.session.get(SavedCalendar, "google").credentials, google_connection)

        page = self.client.get("/settings/calendar/").get_data(as_text=True)
        self.assertIn("Activer Google Agenda", page)
        self.assertIn("AgendaToBill – Test", page)
        first_call = self.http.call_count
        self.fail_google_events = True
        self.assertEqual(self.activate_saved("google").location, "/settings/calendar/")
        self.assertEqual(self.revision(), apple_revision)
        with self.app.app_context():
            self.assertEqual(current_connection().provider, "icloud")
            self.assertIn(self.apple_title, cache_text(RAW_EVENTS_KEY))
            self.assertEqual(SavedCalendar.query.count(), 2)

        self.fail_google_events = False
        self.assertEqual(self.activate_saved("google").location, "/agenda")
        self.assertNotEqual(self.revision(), google_revision)
        agenda = self.client.get("/agenda").get_data(as_text=True)
        self.assertIn(self.google_title, agenda)
        self.assertNotIn(self.apple_title, agenda)
        self.assertTrue(all(call.args[0] == "GET" for call in self.http.call_args_list[first_call:]))
        self.post("/generate", event_ids=google_key, calendar_revision=self.revision())

        with self.app.app_context():
            self.assertEqual(current_connection().provider, "google")
            self.assertEqual({row.provider for row in SavedCalendar.query.all()}, {"google", "icloud"})
            self.assertEqual(cache_text(RAW_EVENTS_KEY), "")
            self.assertEqual(Student.query.count(), 2)
            self.assertEqual(InvoicedEvent.query.count(), 1)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, original[2])
            invoice = InvoiceDocument.query.filter_by(event_key=google_key).one()
            self.assertEqual((invoice.filename, bytes(invoice.content), invoice.invoice_number), original)

    def test_existing_active_connection_is_migrated_without_changing_its_revision(self):
        with self.app.app_context():
            original = encrypt_credentials({"email": "apple@example.invalid", "password": self.apple_password})
            connection = current_connection()
            connection.provider = "icloud"
            connection.credentials = original
            revision = connection.revision
            db.session.commit()

        restarted = runpy.run_path(str(Path(__file__).resolve().parents[1] / "app.py"))["app"]
        with restarted.app_context():
            self.addCleanup(db.engine.dispose)
            connection = current_connection()
            self.assertEqual(connection.provider, "icloud")
            self.assertEqual(connection.revision, revision)
            self.assertIsNone(connection.credentials)
            self.assertEqual(db.session.get(SavedCalendar, "icloud").credentials, original)

    def test_google_refresh_token_stays_server_side(self):
        self.authorize_google()
        self.assertEqual(self.post("/settings/calendar/google/select", calendar_id="test/calendar").location, "/agenda")
        with self.app.app_context():
            connection = db.session.get(SavedCalendar, "google")
            credentials = decrypt_credentials(connection.credentials)
            credentials["expires_at"] = int(time.time()) - 1
            connection.credentials = encrypt_credentials(credentials)
            db.session.commit()
        agenda = self.client.get("/agenda").get_data(as_text=True)
        self.assertIn(self.google_title, agenda)
        with self.app.app_context():
            credentials = decrypt_credentials(db.session.get(SavedCalendar, "google").credentials)
            self.assertEqual(credentials["access_token"], "fake-renewed-access-token")
            self.assertEqual(credentials["refresh_token"], self.refresh_token)
        for token in self.access_token, self.refresh_token, "fake-renewed-access-token":
            self.assertNotIn(token, agenda)
        with self.client.session_transaction() as session:
            self.assertNotIn("calendar_oauth_flow", session)

    def test_local_access_log_omits_oauth_query_parameters(self):
        handler = object.__new__(self.request_handler)
        handler.path = "/settings/calendar/google/callback?code=fake-code&state=fake-state"
        handler.command = "GET"
        handler.request_version = "HTTP/1.1"
        handler.log = mock.Mock()
        handler.log_request(200)
        logged_request = handler.log.call_args.args[2]
        self.assertIn("/settings/calendar/google/callback", logged_request)
        self.assertNotIn("fake-code", logged_request)
        self.assertNotIn("fake-state", logged_request)
