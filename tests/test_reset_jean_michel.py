import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine, func, inspect, select

from agendatobill.models import db
from scripts import reset_jean_michel


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reset_jean_michel.py"


class ResetJeanMichelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.url = f"sqlite:///{root / 'jean-michel.sqlite3'}"
        self.engine = create_engine(self.url)
        self.addCleanup(self.engine.dispose)
        db.metadata.create_all(self.engine)
        self.tables = db.metadata.tables
        with self.engine.begin() as connection:
            connection.execute(self.tables["workspace_owner"].insert(), {"id": 1, "workspace": "jean-michel"})
            connection.execute(self.tables["student"].insert(), {"nom": "Élève fictif", "tarif": 40})
            connection.execute(self.tables["invoiced_event"].insert(), {"event_key": "lesson-1"})
            connection.execute(self.tables["invoice_document"].insert(), [
                {"filename": "original.pdf", "content": b"original", "invoice_number": 1},
                {"filename": "replacement.pdf", "content": b"replacement", "invoice_number": 2},
            ])
            connection.execute(self.tables["invoice_correction"].insert(), {
                "original_filename": "original.pdf", "replacement_filename": "replacement.pdf",
            })
            connection.execute(self.tables["invoice_counter"].insert(), {"last_number": 2})
            connection.execute(self.tables["calendar_connection"].insert(), {"id": 1, "revision": "test-revision"})
            connection.execute(self.tables["saved_calendar"].insert(), {
                "provider": "google", "credentials": b"fake-oauth-secret",
            })
            connection.execute(self.tables["sync_cache"].insert(), {"key": "raw_events", "data_text": "test"})
            connection.exec_driver_sql("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            connection.exec_driver_sql("INSERT INTO unrelated VALUES (1)")

    def command(self, *args, answer="", **overrides):
        env = {**os.environ, "JEAN_MICHEL_DATABASE_URL": self.url, **overrides}
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, input=answer,
                              capture_output=True, text=True, timeout=15)

    def data_counts(self):
        with self.engine.connect() as connection:
            return {
                table.name: connection.scalar(select(func.count()).select_from(table))
                for table in reset_jean_michel.DATA_TABLES
            }

    def test_preview_counts_data_without_exposing_credentials_or_writing(self):
        before = self.data_counts()
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Projet ciblé : SQLite 'jean-michel.sqlite3'", result.stdout)
        self.assertIn("invoice_document : 2", result.stdout)
        self.assertIn("Total à supprimer : 9 ligne(s)", result.stdout)
        self.assertNotIn(self.url, result.stdout + result.stderr)
        self.assertNotIn("fake-oauth-secret", result.stdout + result.stderr)
        self.assertEqual(self.data_counts(), before)

    def test_confirmed_apply_clears_the_data_and_preserves_the_owner_and_schema(self):
        schema = inspect(self.engine).get_table_names()
        result = self.command("--apply", answer="JEAN-MICHEL\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("9 ligne(s) supprimée(s)", result.stdout)
        self.assertEqual(inspect(self.engine).get_table_names(), schema)
        self.assertTrue(all(count == 0 for count in self.data_counts().values()))
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(select(self.tables["workspace_owner"].c.workspace)), "jean-michel")
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM unrelated").scalar_one(), 1)

    def test_apply_refuses_another_workspace_or_a_missing_owner(self):
        owner = self.tables["workspace_owner"]
        before = self.data_counts()
        for workspace in ("primary", None):
            with self.subTest(workspace=workspace):
                with self.engine.begin() as connection:
                    connection.execute(owner.delete())
                    if workspace is not None:
                        connection.execute(owner.insert(), {"id": 1, "workspace": workspace})
                expected = "est absent" if workspace is None else "appartient à un autre espace"
                result = self.command("--apply", answer="JEAN-MICHEL\n")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("pour confirmer", result.stdout)
                self.assertEqual(self.data_counts(), before)

    def test_missing_url_never_uses_another_database_variable(self):
        before = self.data_counts()
        result = self.command("--apply", answer="JEAN-MICHEL\n", JEAN_MICHEL_DATABASE_URL="",
                              DATABASE_URL=self.url, AGENDA_DATABASE_URL=self.url)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("JEAN_MICHEL_DATABASE_URL est obligatoire", result.stderr)
        self.assertEqual(self.data_counts(), before)

    def test_wrong_confirmation_does_not_change_data(self):
        before = self.data_counts()
        result = self.command("--apply", answer="jean-michel\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Confirmation incorrecte", result.stderr)
        self.assertEqual(self.data_counts(), before)

    def test_deleted_rows_are_rolled_back_if_a_table_cannot_be_cleared(self):
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TRIGGER protect_document BEFORE DELETE ON invoice_document
                BEGIN
                    SELECT RAISE(ABORT, 'fake-sensitive-driver-error');
                END
            """)
        before = self.data_counts()
        result = self.command("--apply", answer="JEAN-MICHEL\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("fake-sensitive-driver-error", result.stdout + result.stderr)
        self.assertEqual(self.data_counts(), before)

    def test_marker_is_checked_again_after_waiting_for_confirmation(self):
        before = self.data_counts()

        def confirm(prompt):
            with self.engine.begin() as connection:
                connection.execute(self.tables["workspace_owner"].update().values(workspace="primary"))
            return "JEAN-MICHEL"

        errors = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"JEAN_MICHEL_DATABASE_URL": self.url}),
            mock.patch("builtins.input", side_effect=confirm),
            redirect_stdout(io.StringIO()),
            redirect_stderr(errors),
        ):
            self.assertNotEqual(reset_jean_michel.main(["--apply"]), 0)
        self.assertIn("appartient à un autre espace", errors.getvalue())
        self.assertEqual(self.data_counts(), before)
