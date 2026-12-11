import os
import re
import runpy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from werkzeug.middleware.dispatcher import DispatcherMiddleware

from agendatobill.billing import CalendarOccurrence, CalendarRead, paris_date, stable_event_key
from agendatobill.models import (
    CalendarConnection, InvoiceCounter, InvoiceDocument, InvoiceReview, InvoicedEvent, IssuedLesson, Student,
    WorkspaceOwner, db,
)
from agendatobill.pdf_generator import amount_in_pdf_bytes, generate_pdf_invoice, pdf_plain_text


class RenderProfileTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.simon_database = f"sqlite:///{directory / 'simon.sqlite3'}"
        self.jean_database = f"sqlite:///{directory / 'jean-michel.sqlite3'}"
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENDA_ENV_FILE": str(directory / ".env"),
            "AGENDA_DATABASE_URL": self.simon_database,
            "AGENDA_DATA_DIR": str(directory / "legacy"),
            "AGENDA_INVOICE_DIR": str(directory / "invoices"),
            "APP_USERNAME": "Simon Granger",
            "APP_PASSWORD": "fake-simon-password",
            "SECRET_KEY": "fake-simon-session-key",
            "GOOGLE_CLIENT_ID": "simon-google-client",
            "GOOGLE_CLIENT_SECRET": "fake-simon-google-secret",
            "GOOGLE_SIGN_IN_EMAIL": "simon.test@gmail.com",
            "GOOGLE_SIGN_IN_REDIRECT_URI": "https://agenda.example.invalid/login/google/callback",
            "ICLOUD_EMAIL": "simon@example.invalid",
            "ICLOUD_PASSWORD": "fake-simon-icloud-password",
            "SYNC_START_DATE": "",
            "STARTING_INVOICE_NUMBER": "7",
            "INVOICE_ISSUER_NAME": "Prestataire de test A",
            "INVOICE_ISSUER_SIREN": "000 000 001",
            "JEAN_MICHEL_DATABASE_URL": self.jean_database,
            "JEAN_MICHEL_APP_USERNAME": "Jean-Michel Dusserre",
            "JEAN_MICHEL_APP_PASSWORD": "fake-jean-password",
            "JEAN_MICHEL_SECRET_KEY": "fake-jean-session-key",
            "JEAN_MICHEL_GOOGLE_CLIENT_ID": "jean-google-client",
            "JEAN_MICHEL_GOOGLE_CLIENT_SECRET": "fake-jean-google-secret",
            "JEAN_MICHEL_GOOGLE_SIGN_IN_EMAIL": "jean.test@gmail.com",
            "JEAN_MICHEL_GOOGLE_SIGN_IN_REDIRECT_URI": "https://agenda.example.invalid/jean-michel/login/google/callback",
            "JEAN_MICHEL_ICLOUD_EMAIL": "jean@example.invalid",
            "JEAN_MICHEL_ICLOUD_PASSWORD": "fake-jean-icloud-password",
            "JEAN_MICHEL_SYNC_START_DATE": "",
            "JEAN_MICHEL_STARTING_INVOICE_NUMBER": "1",
            "JEAN_MICHEL_INVOICE_ISSUER_NAME": "Prestataire de test B",
            "JEAN_MICHEL_INVOICE_ISSUER_SIREN": "000 000 002",
        }))
        directory.joinpath("legacy").mkdir()
        directory.joinpath("legacy", "students.json").write_text('{"ancien client simon": {"tarif": 17}}')
        self.entry_point = Path(__file__).resolve().parents[1] / "app.py"
        self.simon = self.start_app()
        self.assertIsInstance(self.simon.wsgi_app, DispatcherMiddleware)
        self.jean = self.simon.wsgi_app.mounts["/jean-michel"].__self__
        for app, database, workspace in (
            (self.simon, self.simon_database, "primary"),
            (self.jean, self.jean_database, "jean-michel"),
        ):
            self.assertEqual(app.config["SQLALCHEMY_DATABASE_URI"], database)
            with app.app_context():
                self.addCleanup(db.engine.dispose)
                self.assertEqual(db.session.get(WorkspaceOwner, 1).workspace, workspace)

        start = (datetime.now(timezone.utc) - timedelta(days=2)).replace(microsecond=0)
        self.key = stable_event_key("icloud", "test-calendar", "test-lesson")
        self.event = CalendarOccurrence(self.key, start, start + timedelta(hours=1), "Cours Camille Martin")
        self.calendar = self.enterContext(mock.patch(
            "agendatobill.calendar_sources.fetch_icloud_events", return_value=CalendarRead([self.event]),
        ))
        self.client = self.simon.test_client()

    def start_app(self):
        return runpy.run_path(str(self.entry_point))["app"]

    def post(self, url, *, page, **data):
        response = self.client.get(page)
        self.assertEqual(response.status_code, 200)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True)).group(1)
        return self.client.post(url, data={"csrf_token": csrf, **data})

    def test_same_url_opens_the_selected_profile_with_independent_sessions_and_data(self):
        login = self.client.get("/login").get_data(as_text=True)
        self.assertIn("Simon Granger", login)
        self.assertIn('href="/jean-michel/login"', login)
        self.assertIn("Jean-Michel Dusserre", login)
        first = self.post("/login", page="/login", username="Simon Granger", password="fake-simon-password")
        self.assertEqual(first.location, "/")
        self.assertEqual(self.client.get("/jean-michel/clients").location, "/jean-michel/login")

        denied = self.post(
            "/jean-michel/login", page="/jean-michel/login",
            username="Simon Granger", password="fake-simon-password",
        )
        self.assertIn("Nom ou mot de passe incorrect", denied.get_data(as_text=True))
        second = self.post(
            "/jean-michel/login", page="/jean-michel/login",
            username="Jean-Michel Dusserre", password="fake-jean-password",
        )
        self.assertEqual(second.location, "/jean-michel/")
        self.assertTrue(any("Path=/jean-michel" in value for value in second.headers.getlist("Set-Cookie")))
        self.assertIn("Ancien Client Simon", self.client.get("/clients").get_data(as_text=True))
        self.assertNotIn("Ancien Client Simon", self.client.get("/jean-michel/clients").get_data(as_text=True))

        for prefix, rate in (("", 31), ("/jean-michel", 52)):
            saved = self.post(f"{prefix}/clients/save", page=f"{prefix}/clients", eleve="Camille Martin", tarif=rate)
            self.assertEqual(saved.location, f"{prefix}/clients")

        filenames = {}
        for app, prefix, email, password, number, rate, issuer, siren in (
            (self.simon, "", "simon@example.invalid", "fake-simon-icloud-password", 7, 31,
             "Prestataire de test A", "000 000 001"),
            (self.jean, "/jean-michel", "jean@example.invalid", "fake-jean-icloud-password", 1, 52,
             "Prestataire de test B", "000 000 002"),
        ):
            page = self.client.get(f"{prefix}/").get_data(as_text=True)
            self.assertIn(f'action="{prefix}/generate"', page)
            self.assertEqual(self.calendar.call_args.args[:2], (email, password))
            with app.app_context():
                revision = db.session.get(CalendarConnection, 1).revision
            issued = self.post(
                f"{prefix}/generate", page=f"{prefix}/", calendar_revision=revision, event_ids=self.key,
            )
            self.assertEqual(issued.location, f"{prefix}/")
            with app.app_context():
                invoice = InvoiceDocument.query.filter_by(event_key=self.key).one()
                self.assertEqual(invoice.invoice_number, number)
                self.assertEqual(invoice.montant, rate)
                self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, number)
                filenames[prefix] = invoice.filename
            pdf = self.client.get(f"{prefix}/view/{filenames[prefix]}").data
            self.assertEqual(amount_in_pdf_bytes(pdf), rate)
            self.assertIn(f"Prestataire : {issuer}", pdf_plain_text(pdf))
            self.assertIn(f"SIREN : {siren}", pdf_plain_text(pdf))

        self.assertEqual(self.client.get(f"/view/{filenames['/jean-michel']}").status_code, 404)
        self.assertEqual(self.client.get(f"/jean-michel/view/{filenames['']}").status_code, 404)

        self.post("/jean-michel/logout", page="/jean-michel/clients")
        self.assertEqual(self.client.get("/jean-michel/clients").location, "/jean-michel/login")
        self.assertEqual(self.client.get("/clients").status_code, 200)

    def test_workspace_without_its_own_issuer_cannot_issue_invoices(self):
        prefix = "/jean-michel"
        self.post(
            f"{prefix}/login", page=f"{prefix}/login",
            username="Jean-Michel Dusserre", password="fake-jean-password",
        )
        self.post(f"{prefix}/clients/save", page=f"{prefix}/clients", eleve="Camille Martin", tarif=52)
        self.client.get(f"{prefix}/")
        with self.jean.app_context():
            revision = db.session.get(CalendarConnection, 1).revision

        with mock.patch.dict(os.environ, {"JEAN_MICHEL_INVOICE_ISSUER_SIREN": ""}):
            issued = self.post(
                f"{prefix}/generate", page=f"{prefix}/", calendar_revision=revision, event_ids=self.key,
            )
        self.assertIn("Facturation bloquée", self.client.get(issued.location).get_data(as_text=True))
        with self.jean.app_context():
            self.assertIsNone(InvoiceDocument.query.filter_by(event_key=self.key).one_or_none())
            self.assertIsNone(db.session.get(InvoiceCounter, 1))
            self.assertIsNone(db.session.get(InvoicedEvent, self.key))

    def test_secondary_workspace_reviews_its_own_invoice_and_rebuilds_its_summary(self):
        prefix = "/jean-michel"
        self.post(
            f"{prefix}/login", page=f"{prefix}/login",
            username="Jean-Michel Dusserre", password="fake-jean-password",
        )
        self.post(f"{prefix}/clients/save", page=f"{prefix}/clients", eleve="Camille Martin", tarif=52)
        with self.jean.app_context():
            filename = generate_pdf_invoice(
                "Camille Martin", paris_date(self.event.start - timedelta(days=1)), 1, 52,
                start=self.event.start - timedelta(days=1), end=self.event.end - timedelta(days=1),
            )
            db.session.commit()

        page = self.client.get(f"{prefix}/").get_data(as_text=True)
        self.assertIn(f'action="{prefix}/invoices/review"', page)
        with self.jean.app_context():
            revision = db.session.get(CalendarConnection, 1).revision
        review = self.post(
            f"{prefix}/invoices/review", page=f"{prefix}/", event_key=self.key, calendar_revision=revision,
            candidate_invoice=filename, link_invoice=filename,
        )
        self.assertEqual(review.location, f"{prefix}/")
        page = self.client.get(review.location).get_data(as_text=True)
        self.assertIn("Ouvrir la facture existante", page)
        self.assertIn(f'href="{prefix}/view/{filename}"', page)
        self.assertIn(f'action="{prefix}/refresh_recap"', page)
        self.assertIn("À vérifier", page)
        self.assertIn("Ouvrir le PDF d’origine n° 1", page)
        correction_path = f"{prefix}/invoices/correction/{self.key}"
        self.assertIn(f'href="{correction_path}"', page)
        preview = self.post(correction_path, page=correction_path, case="unpaid", corrected_amount="52").get_data(as_text=True)
        self.assertIn("Facture rectificative", preview)
        self.assertIn(f'href="{prefix}/view/{filename}"', preview)
        self.assertNotIn(f'href="/view/{filename}"', preview)
        rebuilt = self.post(f"{prefix}/refresh_recap", page=f"{prefix}/")
        self.assertEqual(rebuilt.location, f"{prefix}/")
        with self.jean.app_context():
            self.assertTrue(db.session.get(InvoiceReview, (self.key, filename)).linked)
            self.assertEqual(db.session.get(IssuedLesson, self.key).filename, filename)
            self.assertIsNotNone(db.session.get(InvoiceDocument, "recapitulatif_urssaf.txt"))
        with self.simon.app_context():
            self.assertEqual(InvoiceDocument.query.count(), 0)
            self.assertEqual(InvoiceReview.query.count(), 0)
            self.assertEqual(IssuedLesson.query.count(), 0)

    def test_google_sign_in_uses_the_selected_profiles_address_and_callback(self):
        requests = []
        for prefix, email, client_id in (
            ("", "simon.test@gmail.com", "simon-google-client"),
            ("/jean-michel", "jean.test@gmail.com", "jean-google-client"),
        ):
            response = self.post(f"{prefix}/login/google", page=f"{prefix}/login")
            self.assertEqual(response.status_code, 302)
            authorization = urlsplit(response.location)
            self.assertEqual(authorization.netloc, "accounts.google.com")
            parameters = parse_qs(authorization.query)
            self.assertEqual(parameters["login_hint"], [email])
            self.assertEqual(parameters["client_id"], [client_id])
            self.assertEqual(parameters["redirect_uri"], [f"https://agenda.example.invalid{prefix}/login/google/callback"])
            requests.append(parameters["state"][0])

        with mock.patch("agendatobill.google_oauth.token_response") as token_request:
            response = self.client.get("/login/google/callback", query_string={"state": requests[1], "code": "fake-code"})
            self.assertEqual(response.location, "/login")
            token_request.assert_not_called()

    def test_secondary_workspace_cannot_claim_the_primary_database(self):
        with mock.patch.dict(os.environ, {"JEAN_MICHEL_DATABASE_URL": self.simon_database}):
            with self.assertLogs(level="ERROR") as logged:
                app = self.start_app()
        with app.app_context():
            self.addCleanup(db.engine.dispose)
            self.assertEqual(db.session.get(WorkspaceOwner, 1).workspace, "primary")
            self.assertIsNotNone(db.session.get(Student, "ancien client simon"))
        self.assertNotIsInstance(app.wsgi_app, DispatcherMiddleware)
        self.assertTrue(any("database ownership is invalid" in message for message in logged.output))
