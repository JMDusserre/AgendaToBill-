# AgendaToBill

AgendaToBill is a single-user Flask app for billing guitar lessons. It imports events from iCloud Calendar, lets the user review and select completed lessons, then generates and archives one PDF invoice per selected lesson. The interface and PDFs are in French.

## Run locally

From the repository root, create a virtual environment and install the dependencies. Python 3.14 is the version used for local verification.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

For a new local setup, create a `.env` file in the repository root with these entries. Choose your own password.

```dotenv
APP_USERNAME=Local Admin
APP_PASSWORD=replace-this-with-your-password
```

```sh
python app.py
```

Open [http://localhost:5001](http://localhost:5001) and sign in with the values from `.env`. A fresh local database starts empty unless the application finds legacy files to import. To import calendar events, set `ICLOUD_EMAIL` and `ICLOUD_PASSWORD` using your iCloud email and an Apple app-specific password. Opening **Agenda** or **Factures** triggers a sync.

## Find the code you want to change

- [app.py](app.py) owns the Flask routes, sign-in and CSRF checks. Start here to trace what happens when you click a button or submit a form.
- [templates/](templates/) holds the Jinja HTML. Edit `invoices.html` for the Factures page, `agenda.html` for the calendar, `clients.html` for student records and `login.html` for sign-in. The shared menu is in `base.html`. Page styles and scripts are in [static/](static/).
- [calendar_sync.py](agendatobill/calendar_sync.py) reads CalDAV events and stores the calendar view plus the completed lessons that can be reviewed for billing.
- [billing.py](agendatobill/billing.py) handles student matching, Paris time, recurring events and invoice filenames. A title such as `Cours Camille Martin` matches a student record named `Camille Martin`. Unknown or ambiguous names require a matching record before invoicing.
- [pdf_generator.py](agendatobill/pdf_generator.py) generates PDF invoices, assigns numbers and updates the monthly summary. Edit `generate_pdf_invoice()` to change the PDF wording or issuer details.
- [models.py](agendatobill/models.py) defines how students, invoices, billed lessons and the calendar cache are stored. [database.py](agendatobill/database.py) chooses the database, prepares its schema and imports legacy files at startup.

To trace invoice generation, follow the `/generate` route in `app.py` to `process_events()` in `pdf_generator.py`. Each invoice and its billed-event marker are committed together.

Use English for developer documentation, comments and docstrings. Keep customer-facing text in French.

## Configuration and data

- **Sign-in and sessions.** `APP_USERNAME` and `APP_PASSWORD` protect the app. Set a persistent, private `SECRET_KEY` for an installation that needs sessions to survive restarts. The app generates a key for the current process when the setting is empty.
- **Calendar.** `ICLOUD_EMAIL` and `ICLOUD_PASSWORD` enable iCloud sync. By default the sync looks back 120 days and ahead 62 days. Set `SYNC_START_DATE` to a Paris calendar date in `YYYY-MM-DD` format to replace the look-back boundary.
- **Database.** `AGENDA_DATABASE_URL` takes precedence over `DATABASE_URL`. If both are blank, the app uses SQLite at `data/local.db`. The app loads `.env` from the repository root and its values override matching environment variables.
- **Legacy files.** `AGENDA_DATA_DIR` and `AGENDA_INVOICE_DIR` default to `data/` and `factures/`. At startup, the app can import historical client records, calendar snapshots and PDFs from these directories. New invoices and sync results are stored in the database.
- **Invoice numbering.** `STARTING_INVOICE_NUMBER` defaults to `1`. Startup checks invoice numbers against lesson dates and can rewrite existing numbers. The monthly summary groups invoices by lesson date and does not track receipt of payment.

Git ignores `.env`, the default data directory and legacy invoice files. On Render, set the private values in the service environment. [render.yaml](render.yaml) specifies Gunicorn's `app:app` entry point and the `DATABASE_URL` setting for a persistent PostgreSQL database such as Supabase.

## Run the checks

```sh
python -m unittest discover -s tests -v
```

The tests cover student matching, dates, recurrence, PDF generation and Flask pages. They use sample data and an isolated SQLite database. For a live connection check, run `python scripts/test_caldav.py` after configuring iCloud. This diagnostic connects to the configured account and prints calendar names and matching events to the terminal.
