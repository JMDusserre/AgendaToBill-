import os
import re
import runpy
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from agendatobill.billing import ASSIGNED_CLIENT_MISSING, CalendarOccurrence, CalendarRead, stable_event_key
from agendatobill.models import (
    CalendarConnection,
    EventClientAssignment,
    InvoiceCounter,
    InvoiceDocument,
    InvoicedEvent,
    Student,
    db,
)
from agendatobill.pdf_generator import amount_in_pdf_bytes, pdf_plain_text


class ClientAssociationTests(unittest.TestCase):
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
            "ICLOUD_EMAIL": "test@example.invalid",
            "ICLOUD_PASSWORD": "fake-app-password",
            "SYNC_START_DATE": "",
            "STARTING_INVOICE_NUMBER": "1",
        }))
        entry_point = Path(__file__).resolve().parents[1] / "app.py"
        self.app = runpy.run_path(str(entry_point))["app"]
        self.assertEqual(self.app.config["SQLALCHEMY_DATABASE_URI"], database_uri)
        with self.app.app_context():
            self.addCleanup(db.engine.dispose)
            db.session.add_all([
                Student(nom="émilie martin", tarif=42.5),
                Student(nom="camille martin", tarif=30),
            ])
            db.session.commit()

        start = (datetime.now(timezone.utc) - timedelta(days=2)).replace(microsecond=0)
        lessons = [
            (start, start + timedelta(minutes=90), "Émilie – guitare"),
            (start + timedelta(hours=2), start + timedelta(hours=3), "Cours Camille Martin"),
            (start + timedelta(days=1), start + timedelta(days=1, hours=1), "Émilie – guitare"),
        ]
        self.events = [
            CalendarOccurrence(stable_event_key("icloud", "test-calendar", f"lesson-{i}"), *event)
            for i, event in enumerate(lessons)
        ]
        self.manual_key, self.automatic_key, self.other_occurrence = [event.key for event in self.events]
        self.enterContext(mock.patch(
            "agendatobill.calendar_sources.fetch_icloud_events", return_value=CalendarRead(self.events),
        ))
        self.client = self.app.test_client()
        self.client.get("/login")
        self.assertEqual(self.post("/login", username="Test Admin", password="fake-local-password").location, "/")
        self.client.get("/")

    @property
    def revision(self):
        with self.app.app_context():
            return db.session.get(CalendarConnection, 1).revision

    def post(self, url, **data):
        with self.client.session_transaction() as session:
            csrf = session["csrf_token"]
        return self.client.post(url, data={"csrf_token": csrf, **data})

    def associate(self, key, student_name):
        return self.post(
            "/invoices/associate-client",
            event_key=key,
            student_name=student_name,
            calendar_revision=self.revision,
        )

    def row(self, key):
        page = self.client.get("/").get_data(as_text=True)
        rows = re.findall(r"<tr\b[^>]*>.*?</tr>", page, re.S)
        return next(fragment for fragment in rows if f'value="{key}"' in fragment)

    def create_client(self, key, name, rate, **details):
        return self.post(
            "/invoices/associate-client", action="create", event_key=key,
            eleve=name, tarif=rate, calendar_revision=self.revision, **details,
        )

    def test_manual_choice_persists_bills_at_the_current_rate_and_does_not_duplicate(self):
        self.assertIn("Associer ou créer un client", self.row(self.manual_key))
        self.assertNotIn("Associer ou créer un client", self.row(self.automatic_key))
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Rechercher un client", page)
        self.assertIn("Émilie Martin · 42,50 €/h", page)
        self.associate(self.automatic_key, "émilie martin")
        with self.app.app_context():
            self.assertIsNone(db.session.get(EventClientAssignment, self.automatic_key))
        destination = self.associate(self.manual_key, "émilie martin").location
        self.assertTrue(destination.startswith("/#course-"))

        manual_row = self.row(self.manual_key)
        self.assertIn(f'id="{destination.split("#")[1]}"', manual_row)
        self.assertIn("Émilie Martin", manual_row)
        self.assertIn("Émilie – guitare · 42,50 €/h", manual_row)
        self.assertIn("63,75\N{NO-BREAK SPACE}€", manual_row)
        self.assertIn('data-amount-cents="6375"', manual_row)
        self.assertIn("Modifier l’association", manual_row)
        self.assertNotIn("Émilie Martin", self.row(self.other_occurrence))

        self.post("/clients/save", original="émilie martin", eleve="émilie martin", tarif="45")
        selection = [self.manual_key, self.automatic_key]
        for _ in range(2):
            self.assertEqual(self.post("/generate", event_ids=selection, calendar_revision=self.revision).location, "/")

        with self.app.app_context():
            documents = {
                row.event_key: row for row in InvoiceDocument.query.filter(InvoiceDocument.invoice_number.is_not(None))
            }
            self.assertEqual(set(documents), set(selection))
            manual = documents[self.manual_key]
            self.assertIn("Émilie Martin", pdf_plain_text(manual.content))
            self.assertEqual(manual.montant, 67.5)
            self.assertEqual(amount_in_pdf_bytes(manual.content), 67.5)
            self.assertEqual(documents[self.automatic_key].montant, 30)
            self.assertEqual(InvoicedEvent.query.count(), 2)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 2)

    def test_removed_client_must_be_replaced_before_issuance(self):
        self.associate(self.manual_key, "émilie martin")
        self.post("/clients/delete", eleve="émilie martin")
        self.post("/clients/save", eleve="émilie martin", tarif="72")

        blocked = self.post("/generate", event_ids=self.manual_key, calendar_revision=self.revision)
        self.assertEqual(blocked.location, "/")
        self.assertIn(ASSIGNED_CLIENT_MISSING, self.client.get(blocked.location).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(InvoiceDocument.query.filter_by(event_key=self.manual_key).count(), 0)
            self.assertIsNone(db.session.get(EventClientAssignment, self.manual_key).student_name)

        self.associate(self.manual_key, "camille martin")
        self.post("/generate", event_ids=self.manual_key, calendar_revision=self.revision)
        with self.app.app_context():
            self.assertEqual(InvoiceDocument.query.filter_by(event_key=self.manual_key).one().montant, 45)

    def test_ambiguous_match_accepts_only_an_existing_client(self):
        with self.app.app_context():
            db.session.add(Student(nom="emilie martin", tarif=65))
            db.session.commit()
        self.events[0] = replace(self.events[0], title="Cours Émilie Martin")
        ambiguous_key = self.manual_key
        self.assertIn("Plusieurs fiches", self.row(ambiguous_key))
        self.assertIn("Associer ou créer un client", self.row(ambiguous_key))

        self.associate(ambiguous_key, "fiche inexistante")
        with self.app.app_context():
            self.assertIsNone(db.session.get(EventClientAssignment, ambiguous_key))
        self.associate(ambiguous_key, "émilie martin")
        self.assertIn("42,50 €/h", self.row(ambiguous_key))
        self.post("/generate", event_ids=ambiguous_key, calendar_revision=self.revision)
        with self.app.app_context():
            self.assertEqual(InvoiceDocument.query.filter_by(event_key=ambiguous_key).one().montant, 63.75)

    def test_create_client_from_course_and_review_it_before_billing(self):
        with self.app.app_context():
            Student.query.delete()
            db.session.commit()
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('data-suggested-name="Émilie"', self.row(self.manual_key))
        self.assertLess(page.index("Rechercher un client"), page.index("<summary>Créer un client</summary>"))

        created = self.create_client(
            self.manual_key, "Émilie Durand", "38.5", parent="Clara Durand", adresse="Rue de Paris",
        )
        self.assertEqual(created.status_code, 200)
        destination = created.get_json()["redirect"]
        row = self.row(self.manual_key)
        self.assertIn(f'id="{destination.split("#")[1]}"', row)
        self.assertIn("Émilie Durand", row)
        self.assertIn("38,50 €/h", row)
        with self.app.app_context():
            student = db.session.get(Student, "émilie durand")
            self.assertEqual((student.tarif, student.parent, student.adresse), (38.5, "Clara Durand", "Rue de Paris"))
            self.assertEqual(db.session.get(EventClientAssignment, self.manual_key).student_name, student.nom)
            self.assertEqual(InvoiceDocument.query.filter_by(event_key=self.manual_key).count(), 0)

        self.post("/generate", event_ids=self.manual_key, calendar_revision=self.revision)
        with self.app.app_context():
            self.assertEqual(InvoiceDocument.query.filter_by(event_key=self.manual_key).one().montant, 57.75)

    def test_creation_errors_are_returned_without_creating_or_linking_a_client(self):
        invalid_rate = self.create_client(self.manual_key, "Émilie Durand", "non numérique")
        self.assertEqual(invalid_rate.status_code, 400)
        self.assertIn("tarif", invalid_rate.get_json()["error"])
        duplicate = self.create_client(self.manual_key, "Emilie Martin", "80")
        self.assertEqual(duplicate.status_code, 409)
        self.assertIn("Une fiche correspond déjà", duplicate.get_json()["error"])
        with self.app.app_context():
            self.assertEqual(Student.query.count(), 2)
            self.assertEqual(db.session.get(Student, "émilie martin").tarif, 42.5)
            self.assertIsNone(db.session.get(EventClientAssignment, self.manual_key))
