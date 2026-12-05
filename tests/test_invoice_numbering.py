import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fpdf import FPDF

from agendatobill import pdf_generator
from agendatobill.billing import event_key, parse_event_line
from agendatobill.models import InvoiceCounter, InvoiceDocument, InvoicedEvent, Student, db, save_sync


class InvoiceNumberingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database_uri = f"sqlite:///{root / 'test.sqlite3'}"
        self.enterContext(mock.patch("agendatobill.paths.ROOT", root))
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENDA_ENV_FILE": str(root / ".env"),
            "AGENDA_DATABASE_URL": self.database_uri,
            "AGENDA_DATA_DIR": str(root / "data"),
            "AGENDA_INVOICE_DIR": str(root / "invoices"),
            "STARTING_INVOICE_NUMBER": "1",
        }))
        self.events = [
            "2026-11-15T17:00:00+01:00|2026-11-15T18:00:00+01:00|Cours Camille Martin",
            "2026-11-05T17:00:00+01:00|2026-11-05T18:00:00+01:00|Cours Camille Martin",
        ]
        self.first_key, self.earlier_key = [event_key(*parse_event_line(line)) for line in self.events]

    def start_app(self):
        # Execute the real entry point each time, including database startup.
        entry_point = Path(__file__).resolve().parents[1] / "app.py"
        app = runpy.run_path(str(entry_point))["app"]
        self.assertEqual(app.config["SQLALCHEMY_DATABASE_URI"], self.database_uri)
        with app.app_context():
            self.addCleanup(db.engine.dispose)
        return app

    def add_courses(self):
        db.session.add(Student(nom="camille martin", tarif=40))
        save_sync(self.events, [])

    @staticmethod
    def archived_pdf(number):
        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("Helvetica")
        if number is None:
            pdf.set_title("Facture n° 10")
            pdf.cell(text="Reçu de cours")
        else:
            pdf.cell(text=f"Facture n° {number}")
        return bytes(pdf.output())

    @staticmethod
    def invoice_snapshot(key):
        invoice = InvoiceDocument.query.filter_by(event_key=key).one()
        return invoice.invoice_number, invoice.filename, bytes(invoice.content)

    def test_restart_preserves_first_invoice_after_billing_earlier_lesson(self):
        self.enterContext(mock.patch.dict(os.environ, {"STARTING_INVOICE_NUMBER": "9"}))
        app = self.start_app()
        with app.app_context():
            self.add_courses()
            self.assertEqual(pdf_generator.process_events([self.first_key])["created"], 1)
            first = self.invoice_snapshot(self.first_key)
            self.assertEqual(first[0], 9)

            self.assertEqual(pdf_generator.process_events([self.earlier_key])["created"], 1)
            earlier = self.invoice_snapshot(self.earlier_key)
            self.assertEqual(earlier[0], 10)

            engine = db.engine

        engine.dispose()
        restarted = self.start_app()
        with restarted.app_context():
            self.assertEqual(self.invoice_snapshot(self.first_key), first)
            self.assertEqual(self.invoice_snapshot(self.earlier_key), earlier)
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 10)

    def test_deleting_latest_legacy_invoice_before_first_issuance_preserves_number(self):
        app = self.start_app()
        filename = "Facture_Camille_Martin_15-11-2026_1700-1800_n9.pdf"
        with app.app_context():
            self.add_courses()
            db.session.add_all([
                InvoiceDocument(
                    filename=filename, invoice_number=9, content=self.archived_pdf(9),
                    montant=40, event_key=self.first_key,
                ),
                InvoicedEvent(event_key=self.first_key),
            ])
            db.session.commit()
            self.assertIsNone(db.session.get(InvoiceCounter, 1))

        client = app.test_client()
        with client.session_transaction() as session:
            session["logged_in"] = True
            session["csrf_token"] = "test-token"
        response = client.post("/delete_file", data={"filename": filename, "csrf_token": "test-token"})
        self.assertEqual(response.status_code, 302)

        restarted = self.start_app()
        with restarted.app_context():
            self.assertIsNone(db.session.get(InvoiceDocument, filename))
            self.assertEqual(db.session.get(InvoiceCounter, 1).last_number, 9)
            self.assertEqual(pdf_generator.process_events([self.first_key])["created"], 1)
            self.assertEqual(self.invoice_snapshot(self.first_key)[0], 10)

    def test_unverified_archive_blocks_issuance_and_leaves_archive_intact(self):
        app = self.start_app()
        with app.app_context():
            self.add_courses()
            for number, printed in ((None, 10), (10, 9), (10, None)):
                with self.subTest(stored_number=number, printed_number=printed):
                    filename = "Facture_Archive_01-11-2026_n10.pdf"
                    content = self.archived_pdf(printed)
                    archive = InvoiceDocument(filename=filename, invoice_number=number, content=content)
                    db.session.add(archive)
                    db.session.commit()

                    result = pdf_generator.process_events([self.first_key, self.earlier_key])
                    self.assertEqual(result["created"], 0)
                    self.assertEqual(len(result["warnings"]), 1)
                    self.assertIn(filename, result["warnings"][0])
                    self.assertIsNone(db.session.get(InvoiceCounter, 1))
                    self.assertEqual(InvoicedEvent.query.count(), 0)
                    self.assertEqual(InvoiceDocument.query.count(), 1)
                    self.assertEqual(
                        (archive.invoice_number, archive.filename, bytes(archive.content)),
                        (number, filename, content),
                    )

                    db.session.delete(archive)
                    db.session.commit()

    def test_failed_invoice_transaction_rolls_back_reserved_number(self):
        app = self.start_app()
        with app.app_context():
            self.add_courses()
            db.session.add(InvoicedEvent(event_key=self.first_key))
            db.session.commit()

            # Simulate another request committing the billed marker after our initial read.
            with mock.patch.object(pdf_generator, "invoiced_keys", return_value=set()):
                self.assertEqual(pdf_generator.process_events([self.first_key])["created"], 0)

            self.assertIsNone(db.session.get(InvoiceCounter, 1))
            self.assertEqual(InvoiceDocument.query.count(), 0)
            self.assertEqual(pdf_generator.process_events([self.earlier_key])["created"], 1)
            self.assertEqual(self.invoice_snapshot(self.earlier_key)[0], 1)
