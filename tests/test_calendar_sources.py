import base64
import hashlib
import json
import os
import runpy
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, quote, urlsplit

from caldav.lib.error import NotFoundError
from fpdf import FPDF
from icalendar import Calendar, Event
from sqlalchemy.exc import SQLAlchemyError

from agendatobill import google_calendar, google_oauth, pdf_generator
from agendatobill.billing import event_key, lesson_time_slot, paris_date, stable_event_key
from agendatobill.calendar_sources import current_connection, decrypt_credentials, encrypt_credentials
from agendatobill.invoice_fields import archived_invoice_schedule, pdf_plain_text
from agendatobill.models import (
    AGENDA_EVENTS_KEY,
    RAW_EVENTS_KEY,
    CalendarOAuthFlow,
    InvoiceCounter,
    InvoiceCorrection,
    InvoiceDocument,
    InvoiceReview,
    InvoicedEvent,
    IssuedLesson,
    LegacyInvoiceMatch,
    SavedCalendar,
    Student,
    cache_text,
    db,
)

APPLE_CALENDAR = "https://caldav.example.invalid/user/calendar"


def apple_event(uid, start, end, title="Cours Camille Martin", **properties):
    event = Event()
    for name, value in {"UID": uid, "DTSTART": start, "DTEND": end, "SUMMARY": title, **properties}.items():
        event.add(name, value)
    return event


def apple_resource(*events):
    calendar = Calendar()
    for event in events:
        calendar.add_component(event)
    return SimpleNamespace(icalendar_instance=calendar)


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
        self.start = (datetime.now(timezone.utc) - timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
        self.end = self.start + timedelta(hours=1)
        self.apple_key = stable_event_key("icloud", APPLE_CALENDAR, "apple-lesson")
        self.google_items = None
        self.google_lookup = {}
        self.fail_google_events = False
        self.apple_password = "fake-apple-app-password"
        self.access_token = "fake-google-access-token"
        self.refresh_token = "fake-google-refresh-token"
        self.http = self.enterContext(mock.patch(
            "agendatobill.google_oauth.requests.request", side_effect=self.google_request,
        ))
        self.caldav = self.enterContext(mock.patch("agendatobill.calendar_sync.caldav.DAVClient"))
        caldav_client = self.caldav.return_value.__enter__.return_value
        self.calendars = caldav_client.principal.return_value.calendars
        self.apple_calendar = mock.Mock(url=APPLE_CALENDAR)
        self.apple_calendar.search.return_value = [apple_resource(apple_event("apple-lesson", self.start, self.end))]
        self.apple_calendar.get_event_by_uid.side_effect = self.apple_lookup
        self.calendars.return_value = [self.apple_calendar]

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

    def apple_lookup(self, uid):
        for resource in self.apple_calendar.search.return_value:
            if any(event.get("UID") == uid for event in resource.icalendar_instance.walk("VEVENT")):
                return resource
        raise NotFoundError(uid)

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
                reply = {"items": self.google_items if self.google_items is not None else [{
                    "id": "google-lesson", "summary": self.google_title, "start": {"dateTime": self.start.isoformat()},
                    "end": {"dateTime": self.end.isoformat()},
                }, {
                    "summary": "Journée entière", "start": {"date": "2026-11-15"}, "end": {"date": "2026-11-16"},
                }, {
                    "summary": "Annulé", "status": "cancelled", "start": {"dateTime": self.start.isoformat()},
                    "end": {"dateTime": self.end.isoformat()},
                }]}
            elif "/calendars/test%2Fcalendar/events/" in url:
                reply = self.google_lookup.get(url.rsplit("/", 1)[-1])
                if reply is None:
                    return SimpleNamespace(status_code=404)
                if isinstance(reply, int):
                    return SimpleNamespace(status_code=reply)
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

    def assert_no_invoices(self):
        with self.app.app_context():
            self.assertEqual(InvoicedEvent.query.count(), 0)
            self.assertEqual(InvoiceDocument.query.count(), 0)
            self.assertIsNone(db.session.get(InvoiceCounter, 1))

    def test_complete_empty_icloud_read_invalidates_a_form_opened_before_deletion(self):
        self.connect_apple()
        revision = self.revision()
        self.assertIn(self.apple_key, self.client.get("/").get_data(as_text=True))
        self.apple_calendar.search.return_value = []

        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        self.assertEqual(rejected.status_code, 302)
        self.assertNotEqual(self.revision(), revision)
        self.assert_no_invoices()
        with self.app.app_context():
            self.assertEqual(cache_text(RAW_EVENTS_KEY), "")
            self.assertEqual(cache_text(AGENDA_EVENTS_KEY), "[]")
        self.assertNotIn(self.apple_title, self.client.get("/agenda").get_data(as_text=True))
        self.assertNotIn('name="event_ids"', self.client.get("/").get_data(as_text=True))

    def test_partial_or_failed_icloud_read_keeps_the_agenda_but_blocks_billing(self):
        self.connect_apple()
        revision = self.revision()
        broken_calendar = mock.Mock(url=APPLE_CALENDAR + "-broken")
        broken_calendar.search.side_effect = OSError("Unreachable")
        self.calendars.return_value = [self.apple_calendar, broken_calendar]
        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        self.assert_no_invoices()
        self.assertNotEqual(self.revision(), revision)
        page = self.client.get(rejected.location).get_data(as_text=True)
        self.assertIn("Lecture partielle", page)
        self.assertIn("La facturation est bloquée", page)
        self.assertNotIn('name="event_ids"', page)

        self.calendars.return_value = [broken_calendar]
        agenda = self.client.get("/agenda").get_data(as_text=True)
        self.assertIn("La facturation est bloquée", agenda)
        self.assertIn(self.apple_title, agenda)
        with self.app.app_context():
            self.assertEqual(cache_text(RAW_EVENTS_KEY), "")
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.assert_no_invoices()

        self.calendars.return_value = [self.apple_calendar]
        self.assertIn(self.apple_key, self.client.get("/").get_data(as_text=True))
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        with self.app.app_context():
            self.assertEqual(InvoicedEvent.query.count(), 1)

    def test_recurring_icloud_lesson_keeps_its_identity_when_moved_and_renamed(self):
        uid = "apple-series"
        master = apple_event(uid, self.start, self.end, RRULE={"FREQ": ["DAILY"], "COUNT": [2]})
        self.apple_calendar.search.return_value = [apple_resource(master)]
        self.connect_apple()
        first = stable_event_key("icloud", APPLE_CALENDAR, uid, self.start)
        second = stable_event_key("icloud", APPLE_CALENDAR, uid, self.start + timedelta(days=1))
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn(first, page)
        self.assertIn(second, page)
        self.post("/generate", event_ids=first, calendar_revision=self.revision())

        moved = apple_event(
            uid, self.start + timedelta(hours=3), self.end + timedelta(hours=3),
            "Camille Martin", **{"RECURRENCE-ID": self.start},
        )
        self.apple_calendar.search.return_value = [apple_resource(master, moved)]
        page = self.client.get("/").get_data(as_text=True)
        # The moved event is still on the agenda, but only the other occurrence is billable.
        self.assertIn('"summary": "Camille Martin"', self.client.get("/agenda").get_data(as_text=True))
        self.assertEqual(page.count('name="event_ids"'), 1)
        self.assertNotIn(f'name="event_ids" value="{first}"', page)
        self.assertIn(second, page)
        self.post("/generate", event_ids=[first, second], calendar_revision=self.revision())
        with self.app.app_context():
            invoices = InvoiceDocument.query.filter(InvoiceDocument.invoice_number.is_not(None)).all()
            self.assertEqual({row.event_key for row in invoices}, {first, second})
            self.assertEqual(len(invoices), 2)

    def test_google_original_start_identifies_a_moved_recurring_lesson(self):
        def occurrence(start, original, instance_id, title=self.apple_title):
            return {
                "id": instance_id, "recurringEventId": "google-series",
                "originalStartTime": {"dateTime": original.isoformat()}, "summary": title,
                "start": {"dateTime": start.isoformat()},
                "end": {"dateTime": (start + timedelta(hours=1)).isoformat()},
            }

        following_day = self.start + timedelta(days=1)
        self.google_items = [
            occurrence(self.start, self.start, "instance-1"),
            occurrence(following_day, following_day, "instance-2"),
        ]
        self.authorize_google()
        self.assertEqual(self.post("/settings/calendar/google/select", calendar_id="test/calendar").location, "/agenda")
        first = stable_event_key("google", "test/calendar", "google-series", self.start)
        second = stable_event_key("google", "test/calendar", "google-series", following_day)
        self.post("/generate", event_ids=first, calendar_revision=self.revision())
        self.google_items[0] = occurrence(
            self.start + timedelta(hours=2), self.start, "instance-1", "Camille Martin",
        )
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('"summary": "Camille Martin"', self.client.get("/agenda").get_data(as_text=True))
        self.assertEqual(page.count('name="event_ids"'), 1)
        self.assertNotIn(f'name="event_ids" value="{first}"', page)
        self.assertIn(second, page)
        self.post("/generate", event_ids=[first, second], calendar_revision=self.revision())
        with self.app.app_context():
            self.assertEqual({row.event_key for row in InvoicedEvent.query.all()}, {first, second})
            self.assertEqual(InvoiceDocument.query.filter(InvoiceDocument.invoice_number.is_not(None)).count(), 2)

    def archive_legacy_invoice(self, *, without_event_key=False, duration=1, amount=40):
        legacy = event_key(self.start, self.end, self.apple_title)
        with self.app.app_context():
            filename = pdf_generator.generate_pdf_invoice(
                "Camille Martin", paris_date(self.start), duration, amount, start=self.start, end=self.end,
                event_key=None if without_event_key else legacy,
            )
            if not without_event_key:
                db.session.add(InvoicedEvent(event_key=legacy))
            db.session.commit()
            return legacy, filename, bytes(db.session.get(InvoiceDocument, filename).content)

    def issued_pdfs(self):
        with self.app.app_context():
            return {
                row.filename: (row.invoice_number, bytes(row.content))
                for row in InvoiceDocument.query.filter(InvoiceDocument.invoice_number.is_not(None))
            }

    def move_apple_lesson(self, hours):
        moved = self.start + timedelta(hours=4)
        self.apple_calendar.search.return_value[0] = apple_resource(
            apple_event("apple-lesson", moved, moved + timedelta(hours=hours)),
        )

    def change_apple_lesson(self, change):
        if change == "cancelled":
            self.apple_calendar.search.return_value = []
            return None
        start = self.start + timedelta(days=5) if change == "future" else self.start + timedelta(hours=4)
        end = start + timedelta(hours=2 if change == "longer" else 1)
        self.apple_calendar.search.return_value = [apple_resource(apple_event("apple-lesson", start, end))]
        return start, end

    def check_pending_change(self, change):
        self.connect_apple()
        checkbox = f'name="event_ids" value="{self.apple_key}"'
        self.assertIn(checkbox, self.client.get("/").get_data(as_text=True))
        revision = self.revision()
        updated_times = self.change_apple_lesson(change)

        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        page = self.client.get(rejected.location).get_data(as_text=True)
        self.assertIn("sélection est périmée", page)
        self.assert_no_invoices()
        if change in ("cancelled", "future"):
            self.assertNotIn(checkbox, page)
            self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
            self.assert_no_invoices()
        else:
            self.assertIn(checkbox, page)
            self.assertIn(lesson_time_slot(*updated_times), page)
            self.assertIn(">2.00h<" if change == "longer" else ">1.00h<", page)
            self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
            with self.app.app_context():
                invoice = InvoiceDocument.query.filter_by(event_key=self.apple_key).one()
                self.assertEqual(invoice.montant, 80 if change == "longer" else 40)
        if change == "future":
            with mock.patch("agendatobill.calendar_sources.datetime", wraps=datetime) as clock:
                clock.now.return_value = updated_times[1] + timedelta(minutes=10)
                self.assertIn(checkbox, self.client.get("/").get_data(as_text=True))

    def test_pending_move_replaces_the_old_schedule(self):
        self.check_pending_change("moved")

    def test_pending_duration_change_updates_hours_and_amount(self):
        self.check_pending_change("longer")

    def test_pending_postponed_to_the_future_waits_until_ended(self):
        self.check_pending_change("future")

    def test_pending_cancellation_removes_the_lesson(self):
        self.check_pending_change("cancelled")

    def check_issued_lesson_change(self, change):
        self.connect_apple()
        revision = self.revision()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        original = self.issued_pdfs()
        filename = next(iter(original))
        updated_times = self.change_apple_lesson(change)

        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        page = self.client.get(rejected.location).get_data(as_text=True)
        self.assertIn("sélection est périmée", page)
        self.assertIn('href="/view/' + filename + '"', page)
        self.assertIn("Ouvrir la facture existante", page)
        self.assertNotIn("Cours déjà facturés (", page)
        self.assertNotIn(f'name="event_ids" value="{self.apple_key}"', page)
        if change == "moved":
            self.assertNotIn("À vérifier", page)
        elif updated_times:
            self.assertIn("À vérifier", page)
            self.assertNotIn("Annulé après facturation", page)
            self.assertIn("Ouvrir le PDF d’origine n° 1", page)
            if change == "longer":
                self.assertRegex(page, r"Durée 1,00\s+h → 2,00\s+h")
            else:
                self.assertIn(f"Date {paris_date(self.start)} → {paris_date(updated_times[0])}", page)
        else:
            self.assertIn("À vérifier", page)
            self.assertIn("Annulé après facturation", page)
            self.assertNotIn("Montant proposé", page)

        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.assertEqual(self.issued_pdfs(), original)
        self.assertEqual(self.client.get("/view/" + filename).data, original[filename][1])
        with self.app.app_context():
            row = db.session.get(IssuedLesson, self.apple_key)
            self.assertEqual(json.loads(row.original), [paris_date(self.start), "1.00"])
            self.assertEqual(row.cancelled, change == "cancelled")
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 1)

    def test_issued_same_day_move_with_same_duration_needs_no_review(self):
        self.check_issued_lesson_change("moved")

    def test_issued_duration_change_shows_both_durations(self):
        self.check_issued_lesson_change("longer")

    def test_issued_future_postponement_keeps_the_invoice_and_requires_review(self):
        self.check_issued_lesson_change("future")

    def test_issued_cancellation_preserves_the_original_invoice(self):
        self.check_issued_lesson_change("cancelled")

    def test_preparing_each_correction_keeps_the_archive_and_number_unchanged(self):
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        original = self.issued_pdfs()
        self.change_apple_lesson("longer")
        page = self.client.get("/").get_data(as_text=True)
        path = f"/invoices/correction/{self.apple_key}"
        self.assertIn(f'href="{path}"', page)
        preview = self.client.get(path).get_data(as_text=True)
        self.assertIn("Ouvrir le PDF original", preview)
        self.assertIn("40,00 €", preview)

        for case, expected in (
            ("test", ("Retirer le PDF fictif et reprendre la facturation",)),
            ("unpaid", ("Facture rectificative", "Annule et remplace")),
            ("paid", ("Avoir intégral", "Nouvelle facture")),
        ):
            with self.subTest(case=case):
                prepared = self.post(path, case=case, corrected_amount="80,50")
                self.assertEqual(prepared.status_code, 200)
                page = prepared.get_data(as_text=True)
                self.assertIn("Aperçu de la correction", page)
                self.assertIn("80,50 €", page)
                for label in expected:
                    self.assertIn(label, page)

        rejected = self.post(path, case="unpaid", corrected_amount="-12,345")
        self.assertIn("Saisis un montant en euros", rejected.get_data(as_text=True))
        self.assertEqual(self.issued_pdfs(), original)
        with self.app.app_context():
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 1)

    def open_duration_correction(self, *, original_minutes=60, revised_hours=2.5):
        self.apple_calendar.search.return_value = [apple_resource(
            apple_event("apple-lesson", self.start, self.start + timedelta(minutes=original_minutes)),
        )]
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        original = self.issued_pdfs()
        self.move_apple_lesson(revised_hours)
        self.client.get("/")
        path = f"/invoices/correction/{self.apple_key}"
        fields = {
            "calendar_revision": self.revision(),
            "invoice_filename": next(iter(original)),
            "corrected_amount": "100,00",
        }
        return path, fields, original

    def test_declining_a_duration_correction_preserves_the_invoice(self):
        path, fields, original = self.open_duration_correction()
        response = self.client.get(path)
        self.assertIn("Nouvelle durée", response.text)
        self.assertRegex(response.text, r"2,5\s+heures")
        self.assertIn('value="100,00"', response.text)
        self.assertIn("Saisir un autre montant", response.text)
        self.assertIn('name="decision" value="yes"', response.text)
        self.assertIn('name="decision" value="no"', response.text)
        declined = self.post(path, decision="no", **fields)
        self.assertEqual(declined.location, "/#issued-lesson-changes")
        self.assertEqual(self.issued_pdfs(), original)

    def test_historical_correction_uses_the_stored_total_when_it_determines_a_single_cent_value(self):
        path, fields, original = self.open_duration_correction(revised_hours=0.5)
        with self.app.app_context():
            db.session.get(InvoiceDocument, fields["invoice_filename"]).hourly_rate = None
            db.session.commit()
        with mock.patch.object(pdf_generator, "amount_in_pdf_bytes", return_value=None):
            self.assertRegex(self.client.get("/").text, r"Montant proposé\s*<strong>20,00\s+€")
            form = self.client.get(path).text
            self.assertIn("Montant proposé", form)
            self.assertIn('value="20,00"', form)
        self.assertEqual(self.issued_pdfs(), original)

    def test_suggested_correction_uses_exact_elapsed_time(self):
        path, _, _ = self.open_duration_correction(revised_hours=5 / 3)
        self.assertIn('value="66,67"', self.client.get(path).text)

    def test_fifty_minutes_corrected_to_one_hour_uses_the_archived_rate_after_client_rate_changes(self):
        path, fields, original = self.open_duration_correction(original_minutes=50, revised_hours=1)
        original_filename = fields["invoice_filename"]
        self.assertEqual(pdf_generator.amount_in_pdf_bytes(original[original_filename][1]), 33.33)
        with self.app.app_context():
            invoice = db.session.get(InvoiceDocument, original_filename)
            self.assertEqual(invoice.hourly_rate, "40.0")
            db.session.get(Student, "camille martin").tarif = 95
            db.session.commit()

        self.assertRegex(self.client.get("/").text, r"Montant proposé\s*<strong>40,00\s+€")
        form = self.client.get(path).text
        self.assertIn('value="40,00"', form)
        self.assertNotIn("40,16", form)
        fields["corrected_amount"] = "40,16"
        response = self.post(path, decision="yes", case="unpaid", **fields)
        self.assertEqual(response.status_code, 302, response.text)
        with self.app.app_context():
            correction = db.session.get(InvoiceCorrection, original_filename)
            replacement = db.session.get(InvoiceDocument, correction.replacement_filename)
            self.assertEqual(replacement.hourly_rate, "40.0")
            replacement_filename = replacement.filename
        pdf = self.client.get(f"/view/{replacement_filename}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf_generator.amount_in_pdf_bytes(pdf.data), 40.0)
        self.assertEqual(self.issued_pdfs()[original_filename], original[original_filename])

    def test_historical_fifty_minute_invoice_requires_an_explicit_amount_even_with_exact_duration(self):
        self.end = self.start + timedelta(minutes=50)
        self.apple_calendar.search.return_value = [apple_resource(apple_event("apple-lesson", self.start, self.end))]
        _, filename, _ = self.archive_legacy_invoice(duration=50 / 60, amount=33.33)
        with self.app.app_context():
            db.session.get(InvoiceDocument, filename).lesson_duration_seconds = None
            db.session.commit()
        original = self.issued_pdfs()
        self.connect_apple()
        self.move_apple_lesson(1)
        self.assertNotIn("Montant proposé", self.client.get("/").text)
        path = f"/invoices/correction/{self.apple_key}"
        form = self.client.get(path)
        self.assertIn("ne permettent pas de calculer un montant fiable", form.text)
        self.assertIn('name="corrected_amount" type="text" inputmode="decimal" value=""', form.text)

        fields = {"calendar_revision": self.revision(), "invoice_filename": filename, "corrected_amount": "40,16"}
        rejected = self.post(path, decision="yes", case="unpaid", **fields)
        self.assertIn("Saisis le montant corrigé", rejected.text)
        self.assertNotIn('value="40,16"', rejected.text)
        self.assertEqual(self.issued_pdfs(), original)

        fields["corrected_amount"] = "40,00"
        confirmed = self.post(path, decision="yes", case="unpaid", use_custom_amount="1", **fields)
        self.assertEqual(confirmed.status_code, 302, confirmed.text)
        with self.app.app_context():
            correction = db.session.get(InvoiceCorrection, filename)
            replacement = db.session.get(InvoiceDocument, correction.replacement_filename)
            self.assertIsNone(replacement.hourly_rate)
            self.assertEqual(pdf_generator.amount_in_pdf_bytes(replacement.content), 40.0)
        self.assertEqual(self.issued_pdfs()[filename], original[filename])

    def test_confirming_a_duration_correction_issues_one_replacement(self):
        cell = FPDF.cell

        def cell_without_issue_date(pdf, *args, **kwargs):
            if not kwargs.get("txt", "").startswith("Date d'émission : "):
                return cell(pdf, *args, **kwargs)

        # Older PDFs recorded the issue date in metadata only.
        with mock.patch.object(FPDF, "cell", cell_without_issue_date):
            path, fields, original = self.open_duration_correction()
        original_name = fields["invoice_filename"]
        with self.app.app_context():
            client = db.session.get(Student, "camille martin")
            client.parent = "Autre destinataire"
            client.tarif = 90
            db.session.commit()
        # A stale or autofilled field may still contain the original total.
        fields["corrected_amount"] = "40,00"
        response = self.post(path, decision="yes", case="unpaid", **fields)
        self.assertEqual(response.status_code, 302, response.text)
        page = self.client.get(response.location).text
        self.assertIn("Ouvrir la facture mise à jour", page)
        self.assertIn("100.00 €", page)
        self.assertNotIn("À vérifier", page)
        pdfs = self.issued_pdfs()
        self.assertEqual(len(pdfs), 2)
        self.assertEqual(pdfs[original_name], original[original_name])
        amended_name = next(name for name in pdfs if name != original_name)
        number, document = pdfs[amended_name]
        self.assertIn(f'href="/view/{amended_name}">Ouvrir la facture mise à jour', page)
        self.assertEqual(self.client.get(f"/view/{amended_name}").data, document)
        self.assertEqual(number, 2)
        self.assertEqual(archived_invoice_schedule(document).duration, "2.50")
        self.assertIn("Annule et remplace la facture n° 1 du", pdf_plain_text(document))
        self.assertIn("Facturé à : Camille Martin", pdf_plain_text(document))
        self.assertEqual(pdf_generator.amount_in_pdf_bytes(document), 100.0)
        self.post(path, decision="yes", case="unpaid", **fields)
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.post("/delete_file", filename=original_name)
        self.assertEqual(self.issued_pdfs(), pdfs)

    def test_confirming_a_custom_amount_requires_an_explicit_choice(self):
        path, fields, original = self.open_duration_correction()
        fields["corrected_amount"] = ""
        rejected = self.post(path, decision="yes", case="unpaid", use_custom_amount="1", **fields)
        self.assertIn("Saisis le montant corrigé avant de valider", rejected.text)
        self.assertEqual(self.issued_pdfs(), original)

        fields["corrected_amount"] = "95,50"
        response = self.post(path, decision="yes", case="unpaid", use_custom_amount="1", **fields)
        self.assertEqual(response.status_code, 302)
        corrected_pdf = next(content for number, content in self.issued_pdfs().values() if number == 2)
        self.assertEqual(pdf_generator.amount_in_pdf_bytes(corrected_pdf), 95.50)

    def test_issued_invoice_shows_the_archived_client_date_number_and_total(self):
        with self.app.app_context():
            db.session.get(Student, "camille martin").parent = "Émilie Martin (parent)"
            db.session.commit()
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        filename = next(iter(self.issued_pdfs()))
        with self.app.app_context():
            invoice = db.session.get(InvoiceDocument, filename)
            issue_date = paris_date(invoice.created_at.replace(tzinfo=timezone.utc))
            db.session.get(Student, "camille martin").parent = "Nouveau destinataire"
            db.session.get(Student, "camille martin").tarif = 95
            db.session.commit()

        page = self.client.get("/", query_string={"search": "Émilie Martin"}).text
        self.assertIn("Factures émises", page)
        href = "/view/" + quote(filename, safe="()")
        self.assertIn(f'href="{href}"', page)
        self.assertEqual(self.client.get(href).status_code, 200)
        self.assertIn("Facture n° 1", page)
        self.assertIn("Émilie Martin (parent)", page)
        self.assertIn(f"Émise le {issue_date}", page)
        self.assertIn("40,00\N{NO-BREAK SPACE}€", page)
        self.assertNotIn("Nouveau destinataire", page)

    def test_confirming_a_paid_duration_correction_issues_credit_and_new_invoice(self):
        path, fields, original = self.open_duration_correction()
        fields.pop("corrected_amount")
        response = self.post(path, decision="yes", case="paid", **fields)
        self.assertEqual(response.status_code, 302, response.text)
        page = self.client.get(response.location).text
        self.assertIn("Avoir intégral", page)
        self.assertIn("Chiffre d'affaires acté : 100.00 €", page)
        self.assertNotIn("À vérifier", page)
        with self.app.app_context():
            chain = db.session.get(InvoiceCorrection, fields["invoice_filename"])
            credit = db.session.get(InvoiceDocument, chain.credit_filename)
            replacement = db.session.get(InvoiceDocument, chain.replacement_filename)
            recap = db.session.get(InvoiceDocument, pdf_generator.RECAP_FILENAME)
            self.assertEqual((credit.invoice_number, replacement.invoice_number), (2, 3))
            self.assertIn("Avoir intégral sur la facture n° 1 du", pdf_plain_text(credit.content))
            self.assertIn("Suite à l'avoir n° 2 sur la facture n° 1 du", pdf_plain_text(replacement.content))
            self.assertEqual((credit.montant, replacement.montant), (40.0, 100.0))
            self.assertEqual(pdf_generator.amount_in_pdf_bytes(credit.content), 40.0)
            self.assertEqual(pdf_generator.amount_in_pdf_bytes(replacement.content), 100.0)
            self.assertIn(b"TOTAL FACTURE : 100.00 EUR", recap.content)
        self.assertEqual(self.issued_pdfs()[fields["invoice_filename"]], original[fields["invoice_filename"]])

    def test_paid_correction_rolls_back_the_credit_if_the_new_invoice_fails(self):
        path, fields, original = self.open_duration_correction()
        generate = pdf_generator.generate_pdf_invoice

        def fail_on_replacement(*args, **kwargs):
            if kwargs.get("credit"):
                return generate(*args, **kwargs)
            raise SQLAlchemyError("Simulated invoice write failure")

        with mock.patch.object(pdf_generator, "generate_pdf_invoice", side_effect=fail_on_replacement):
            response = self.post(path, decision="yes", case="paid", **fields)
        self.assertIn("La correction n’a pas pu être enregistrée", response.text)
        self.assertEqual(self.issued_pdfs(), original)
        with self.app.app_context():
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 1)
            self.assertEqual(InvoiceCorrection.query.count(), 0)
        self.assertEqual(self.post(path, decision="yes", case="paid", **fields).status_code, 302)

    def test_confirming_after_another_duration_change_or_sync_failure_is_blocked(self):
        path, fields, original = self.open_duration_correction()
        self.move_apple_lesson(3)
        response = self.post(path, decision="yes", case="unpaid", **fields)
        self.assertEqual(response.status_code, 302)
        self.assertIn("sélection est périmée", self.client.get(response.location).text)
        self.assertEqual(self.issued_pdfs(), original)

        fields["calendar_revision"] = self.revision()
        self.apple_calendar.search.side_effect = OSError("Unreachable")
        response = self.post(path, decision="yes", case="unpaid", **fields)
        self.assertEqual(response.status_code, 302)
        self.assertIn("synchronisation complète", self.client.get(response.location).text)
        self.assertEqual(self.issued_pdfs(), original)

    def test_confirmed_cancellation_prepares_a_credit_without_another_invoice(self):
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        original = self.issued_pdfs()
        self.change_apple_lesson("cancelled")
        self.client.get("/")
        path = f"/invoices/correction/{self.apple_key}"
        for case in ("unpaid", "paid"):
            with self.subTest(case=case):
                page = self.post(path, case=case).get_data(as_text=True)
                self.assertIn("Avoir intégral", page)
                self.assertIn("40,00 €", page)
                self.assertIn("Cours annulé", page)
                self.assertNotIn("Nouvelle facture", page)
                self.assertNotIn("Facture rectificative", page)
        self.assertEqual(self.issued_pdfs(), original)

    def test_restoring_the_printed_fields_clears_the_alert_and_preserves_the_invoice(self):
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        original = self.issued_pdfs()
        self.change_apple_lesson("future")
        self.assertIn("À vérifier", self.client.get("/").get_data(as_text=True))
        self.change_apple_lesson("moved")
        self.assertNotIn("À vérifier", self.client.get("/").get_data(as_text=True))
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.assertEqual(self.issued_pdfs(), original)

    def test_partial_read_or_another_calendar_does_not_cancel_an_issued_lesson(self):
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        original = self.issued_pdfs()
        self.apple_calendar.search.return_value = []
        other = mock.Mock(url=APPLE_CALENDAR + "-other")
        other.search.side_effect = OSError("Unreachable")
        self.calendars.return_value = [self.apple_calendar, other]
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Lecture partielle", page)
        self.assertNotIn("Annulé après facturation", page)
        self.apple_calendar.get_event_by_uid.assert_not_called()

        other.search.side_effect = None
        other.search.return_value = []
        self.calendars.return_value = [other]
        self.assertNotIn("Annulé après facturation", self.client.get("/").get_data(as_text=True))
        with self.app.app_context():
            self.assertFalse(db.session.get(IssuedLesson, self.apple_key).cancelled)
        self.assertEqual(self.issued_pdfs(), original)

    def test_missing_icloud_occurrence_needs_an_explicit_exclusion(self):
        uid = "apple-series"
        rule = {"FREQ": ["DAILY"], "COUNT": [2]}
        master = apple_event(uid, self.start, self.end, RRULE=rule)
        self.apple_calendar.search.return_value = [apple_resource(master)]
        self.connect_apple()
        key = stable_event_key("icloud", APPLE_CALENDAR, uid, self.start)
        self.post("/generate", event_ids=key, calendar_revision=self.revision())
        original = self.issued_pdfs()

        self.apple_calendar.search.return_value = []
        self.apple_calendar.get_event_by_uid.side_effect = None
        moved = self.start + timedelta(days=100)
        self.apple_calendar.get_event_by_uid.return_value = apple_resource(
            apple_event(uid, moved, moved + timedelta(hours=1), RRULE=rule),
        )
        self.assertNotIn("Annulé après facturation", self.client.get("/").get_data(as_text=True))
        with self.app.app_context():
            self.assertFalse(db.session.get(IssuedLesson, key).cancelled)

        master.add("EXDATE", self.start)
        self.apple_calendar.get_event_by_uid.return_value = apple_resource(master)
        self.assertIn("Annulé après facturation", self.client.get("/").get_data(as_text=True))
        self.assertEqual(self.issued_pdfs(), original)

    def test_icloud_can_find_a_lesson_moved_past_the_sync_window(self):
        self.connect_apple()
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.apple_calendar.search.return_value = []
        self.apple_calendar.get_event_by_uid.side_effect = None
        moved = self.start + timedelta(days=100)
        end = moved + timedelta(hours=2)
        self.apple_calendar.get_event_by_uid.return_value = apple_resource(apple_event("apple-lesson", moved, end))
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("À vérifier", page)
        self.assertIn(paris_date(moved), page)
        self.assertNotIn("Annulé après facturation", page)

    def test_google_checks_a_missing_issued_lesson_before_reporting_cancellation(self):
        def occurrence(start, end):
            return {
                "id": "google-lesson", "summary": self.apple_title,
                "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
            }

        self.google_items = [occurrence(self.start, self.end)]
        self.authorize_google()
        self.assertEqual(self.post("/settings/calendar/google/select", calendar_id="test/calendar").location, "/agenda")
        key = stable_event_key("google", "test/calendar", "google-lesson")
        self.post("/generate", event_ids=key, calendar_revision=self.revision())
        original = self.issued_pdfs()
        self.google_items = []
        self.google_lookup["google-lesson"] = 503
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Impossible de vérifier les cours facturés", page)
        self.assertNotIn("Annulé après facturation", page)
        with self.app.app_context():
            self.assertFalse(db.session.get(IssuedLesson, key).cancelled)

        moved = self.start + timedelta(days=100)
        self.google_lookup["google-lesson"] = occurrence(moved, moved + timedelta(hours=1))
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("À vérifier", page)
        self.assertNotIn("Annulé après facturation", page)

        self.google_lookup["google-lesson"] = {"id": "google-lesson", "status": "cancelled"}
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Annulé après facturation", page)
        self.assertEqual(self.issued_pdfs(), original)

    def check_linked_move(self, hours, *, legacy):
        self.connect_apple()
        form = self.client.get("/").get_data(as_text=True)
        self.assertIn(f'name="event_ids" value="{self.apple_key}"', form)
        old_revision = self.revision()
        if legacy:
            self.archive_legacy_invoice()
            self.client.get("/")
            with self.app.app_context():
                self.assertTrue(db.session.get(LegacyInvoiceMatch, self.apple_key).confirmed)
        else:
            self.post("/generate", event_ids=self.apple_key, calendar_revision=old_revision)
        original = self.issued_pdfs()
        self.assertEqual(len(original), 1)
        self.move_apple_lesson(hours)

        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=old_revision)
        page = self.client.get(rejected.location).get_data(as_text=True)
        self.assertIn("sélection est périmée", page)
        self.assertIn("Ouvrir la facture existante", page)
        if hours == 2:
            self.assertIn("Ouvrir le PDF d’origine n° 1", page)
        else:
            self.assertNotIn("À vérifier", page)
        self.assertNotIn('name="event_ids"', page)
        self.assertEqual(self.issued_pdfs(), original)
        self.assertNotEqual(self.revision(), old_revision)

        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.assertIn("Ouvrir la facture existante", self.client.get(rejected.location).get_data(as_text=True))
        filename = next(iter(original))
        self.assertEqual(self.client.get("/view/" + filename).data, original[filename][1])
        self.assertEqual(self.issued_pdfs(), original)

    def test_move_and_change_duration_keeps_the_existing_invoice(self):
        self.check_linked_move(2, legacy=False)

    def test_move_only_keeps_the_existing_invoice(self):
        self.check_linked_move(1, legacy=False)

    def test_move_and_change_duration_keeps_a_linked_legacy_invoice(self):
        self.check_linked_move(2, legacy=True)

    def test_move_only_keeps_a_linked_legacy_invoice(self):
        self.check_linked_move(1, legacy=True)

    def check_unlinked_move(self, hours, *, without_event_key):
        self.connect_apple()
        form = self.client.get("/").get_data(as_text=True)
        self.assertIn(f'name="event_ids" value="{self.apple_key}"', form)
        old_revision = self.revision()
        legacy, filename, original_pdf = self.archive_legacy_invoice(without_event_key=without_event_key)
        self.move_apple_lesson(hours)

        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=old_revision)
        page = self.client.get(rejected.location).get_data(as_text=True)
        self.assertIn("sélection est périmée", page)
        self.assertIn("Lier cette facture au cours", page)
        self.assertNotIn('name="event_ids"', page)
        self.assertEqual(self.issued_pdfs(), {filename: (1, original_pdf)})

        revision = self.revision()
        rejected = self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        self.assertIn("rapprochement ambigu", self.client.get(rejected.location).get_data(as_text=True))
        self.assertEqual(self.issued_pdfs(), {filename: (1, original_pdf)})
        rejected_review = self.post(
            "/invoices/review", event_key=self.apple_key, calendar_revision=old_revision,
            candidate_invoice=filename, link_invoice=filename,
        )
        self.assertIn("sélection est périmée", self.client.get(rejected_review.location).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(InvoiceReview.query.count(), 0)

        linked = self.post(
            "/invoices/review", event_key=self.apple_key, calendar_revision=revision,
            candidate_invoice=filename, link_invoice=filename,
        )
        page = self.client.get(linked.location).get_data(as_text=True)
        self.assertIn("Ouvrir la facture existante", page)
        if hours == 2:
            self.assertIn("À vérifier", page)
            self.assertRegex(page, r"Durée 1,00\s+h → 2,00\s+h")
        else:
            self.assertNotIn("À vérifier", page)
        self.client.get("/")
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        with self.app.app_context():
            self.assertTrue(db.session.get(InvoiceReview, (self.apple_key, filename)).linked)
            invoice = db.session.get(InvoiceDocument, filename)
            self.assertEqual(invoice.event_key, None if without_event_key else legacy)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 1)
        self.assertEqual(self.issued_pdfs(), {filename: (1, original_pdf)})

    def test_unlinked_legacy_invoice_requires_review_after_move_and_duration_change(self):
        self.check_unlinked_move(2, without_event_key=False)

    def test_keyless_legacy_invoice_requires_review_after_move_only(self):
        self.check_unlinked_move(1, without_event_key=True)

    def test_incomplete_legacy_invoice_shows_unknown_duration_without_guessing(self):
        _, filename, _ = self.archive_legacy_invoice(without_event_key=True)
        incomplete = FPDF()
        incomplete.add_page()
        incomplete.set_font("Helvetica")
        incomplete.cell(120, 10, "Facture n° 1")
        incomplete.cell(120, 10, f"Date du cours : {paris_date(self.start)}")
        content = bytes(incomplete.output())
        with self.app.app_context():
            db.session.get(InvoiceDocument, filename).content = content
            db.session.commit()

        self.connect_apple()
        linked = self.post(
            "/invoices/review", event_key=self.apple_key, calendar_revision=self.revision(),
            candidate_invoice=filename, link_invoice=filename,
        )
        page = self.client.get(linked.location).get_data(as_text=True)
        self.assertIn("Données d’origine incomplètes", page)
        self.assertIn("Durée indisponible", page)
        self.assertIn("Ouvrir le PDF d’origine n° 1", page)
        self.assertNotIn(f'name="event_ids" value="{self.apple_key}"', page)

        with self.app.app_context():
            row = db.session.get(IssuedLesson, self.apple_key)
            self.assertEqual(json.loads(row.original), [paris_date(self.start), None])
            # Earlier versions could populate missing originals from the observed occurrence.
            row.original = row.latest
            row.original_source = "observed"
            db.session.commit()
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Durée indisponible", page)
        with self.app.app_context():
            self.assertEqual(json.loads(db.session.get(IssuedLesson, self.apple_key).original),
                             [paris_date(self.start), None])
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        self.assertEqual(self.issued_pdfs(), {filename: (1, content)})

    def test_two_distinct_lessons_for_same_student_can_be_billed_after_review(self):
        _, filename, original_pdf = self.archive_legacy_invoice()
        starts = [self.start + timedelta(hours=5), self.start + timedelta(days=1)]
        keys = [stable_event_key("icloud", APPLE_CALENDAR, f"separate-{i}") for i in range(len(starts))]
        self.apple_calendar.search.return_value = [
            apple_resource(apple_event(f"separate-{i}", start, start + timedelta(hours=1)))
            for i, start in enumerate(starts)
        ]
        self.connect_apple()
        page = self.client.get("/").get_data(as_text=True)
        self.assertEqual(page.count("Confirmer qu’il s’agit d’un autre cours"), 2)
        revision = self.revision()
        self.post("/generate", event_ids=keys, calendar_revision=revision)
        self.assertEqual(self.issued_pdfs(), {filename: (1, original_pdf)})

        self.post("/invoices/review", event_key=keys[0], calendar_revision=revision, different="1")
        with self.app.app_context():
            self.assertEqual(InvoiceReview.query.count(), 0)
        for key in keys:
            confirmed = self.post(
                "/invoices/review", event_key=key, calendar_revision=revision, candidate_invoice=filename, different="1",
            )
            self.assertIn("Cours distinct confirmé", self.client.get(confirmed.location.split("#")[0]).get_data(as_text=True))

        self.post("/generate", event_ids=keys, calendar_revision=revision)
        self.post("/generate", event_ids=keys, calendar_revision=revision)
        with self.app.app_context():
            issued = InvoiceDocument.query.filter(InvoiceDocument.event_key.in_(keys)).all()
            self.assertEqual({row.invoice_number for row in issued}, {2, 3})
            self.assertEqual({row.event_key for row in issued}, set(keys))
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 3)
        self.assertEqual(self.issued_pdfs()[filename], (1, original_pdf))

    def test_exact_legacy_match_survives_restart_and_a_move_preserving_the_pdf(self):
        legacy, filename, pdf = self.archive_legacy_invoice()
        self.connect_apple()
        with self.app.app_context():
            match = db.session.get(LegacyInvoiceMatch, self.apple_key)
            self.assertTrue(match.confirmed)
            self.assertEqual(match.legacy_key, legacy)

        # A new application instance reads the same archive and saved CalDAV connection.
        restarted = runpy.run_path(str(Path(__file__).resolve().parents[1] / "app.py"))["app"]
        self.client = restarted.test_client()
        self.client.get("/login")
        self.login()
        self.apple_calendar.search.return_value = [
            apple_resource(apple_event(
                "apple-lesson", self.start + timedelta(hours=2), self.end + timedelta(hours=2), "Camille Martin",
            )),
        ]
        self.assertNotIn('name="event_ids"', self.client.get("/").get_data(as_text=True))
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        with restarted.app_context():
            self.addCleanup(db.engine.dispose)
            invoice = InvoiceDocument.query.one()
            self.assertEqual((invoice.event_key, invoice.filename, bytes(invoice.content), invoice.invoice_number),
                             (legacy, filename, pdf, 1))
            self.assertIsNotNone(db.session.get(InvoicedEvent, legacy))

    def test_ambiguous_historical_match_is_reported_and_stays_blocked_after_a_move(self):
        _, filename, original_pdf = self.archive_legacy_invoice()
        self.apple_calendar.search.return_value.append(apple_resource(
            apple_event("other-lesson", self.start, self.end),
        ))
        self.connect_apple()
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("rapprochement ambigu", page)
        self.assertNotIn('name="event_ids"', page)
        self.apple_calendar.search.return_value = [apple_resource(
            apple_event("apple-lesson", self.start + timedelta(hours=2), self.end + timedelta(hours=2)),
        )]
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("rapprochement ambigu", page)
        self.post("/generate", event_ids=self.apple_key, calendar_revision=self.revision())
        with self.app.app_context():
            self.assertEqual(InvoiceDocument.query.count(), 1)
            self.assertEqual([row.confirmed for row in LegacyInvoiceMatch.query.all()], [False, False])

        linked = self.post(
            "/invoices/review", event_key=self.apple_key, calendar_revision=self.revision(),
            candidate_invoice=filename, link_invoice=filename,
        )
        self.assertIn("Ouvrir la facture existante", self.client.get(linked.location).get_data(as_text=True))
        other = stable_event_key("icloud", APPLE_CALENDAR, "other-lesson")
        self.apple_calendar.search.return_value.append(apple_resource(
            apple_event("other-lesson", self.start, self.end),
        ))
        self.assertIn("Facture déjà liée à un autre cours", self.client.get("/").get_data(as_text=True))
        duplicate_link = self.post(
            "/invoices/review", event_key=other, calendar_revision=self.revision(),
            candidate_invoice=filename, link_invoice=filename,
        )
        self.assertIn("Cette facture ne peut plus être liée", self.client.get(duplicate_link.location).get_data(as_text=True))
        self.assertEqual(self.issued_pdfs(), {filename: (1, original_pdf)})
        with self.app.app_context():
            self.assertEqual(InvoiceReview.query.count(), 1)

    def test_recap_failure_leaves_the_emission_successful_and_can_be_retried(self):
        self.connect_apple()
        revision = self.revision()
        with mock.patch.object(pdf_generator, "store_recap", side_effect=RuntimeError("recap unavailable")):
            with self.assertLogs(level="ERROR"):
                issued = self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
            page = self.client.get(issued.location).get_data(as_text=True)
        self.assertIn("1 facture(s) créée(s).", page)
        self.assertIn("Le récapitulatif URSSAF n’a pas été actualisé", page)
        self.assertIn("Recalculer le récapitulatif URSSAF", page)
        with self.app.app_context():
            invoice = InvoiceDocument.query.one()
            original = (invoice.filename, bytes(invoice.content), invoice.invoice_number)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 1)
            self.assertIsNotNone(db.session.get(InvoicedEvent, self.apple_key))
        self.post("/generate", event_ids=self.apple_key, calendar_revision=revision)
        rebuilt = self.post("/refresh_recap")
        self.assertIn("Récapitulatif URSSAF recalculé", self.client.get(rebuilt.location).get_data(as_text=True))
        with self.app.app_context():
            invoice = InvoiceDocument.query.filter_by(event_key=self.apple_key).one()
            self.assertEqual((invoice.filename, bytes(invoice.content), invoice.invoice_number), original)
            self.assertEqual(InvoiceDocument.query.count(), 2)
            recap = db.session.get(InvoiceDocument, pdf_generator.RECAP_FILENAME)
            self.assertIn(b"40.00 EUR", recap.content)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 1)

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
        google_key = stable_event_key("google", "test/calendar", "google-lesson")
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
        google_key = stable_event_key("google", "test/calendar", "google-lesson")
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
