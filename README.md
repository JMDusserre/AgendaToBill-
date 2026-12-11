# AgendaToBill

AgendaToBill is a Flask app for billing guitar lessons. Each workspace imports events from Apple iCloud or Google Calendar, lets its user review and select completed lessons, then generates and archives one PDF invoice per selected lesson. The interface and PDFs are in French.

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
SECRET_KEY=replace-this-with-a-random-persistent-secret
```


```sh
python app.py
```

Open [http://localhost:5001](http://localhost:5001) and sign in with the values from `.env`. On first sign-in, choose a provider on **Connecter mon agenda**. The same screen is available under **Réglages**. A fresh local database starts empty unless the application finds legacy files to import. Opening **Agenda** or **Factures** triggers a sync.

### Sign in with Google

The login screen also offers **Se connecter avec Google**. Each workspace supports one configured Google address. The local name and password continue to work. Google sign-in asks for identity and email, and calendar access is granted separately in **Réglages**.

1. In Google Auth Platform, open the **Web application** OAuth client and add `http://localhost:5001/login/google/callback` to **Authorized redirect URIs**. Keep the calendar callback if you use Google Agenda. Add the Google account to **Test users** when the OAuth app is in Testing. [Google OpenID Connect setup](https://developers.google.com/identity/openid-connect/openid-connect)
2. In your profile’s `.env`, set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_SIGN_IN_EMAIL` to the Gmail or Google Workspace address allowed to sign in. The local redirect URI above is the default. Set `GOOGLE_SIGN_IN_REDIRECT_URI` only if you registered a different callback.
3. Restart the app and open [http://localhost:5001/login](http://localhost:5001/login). Click **Se connecter avec Google** and choose the authorized account. Use the same host as the callback so the browser can return with the sign-in session.

## Connect a calendar

- **Apple iCloud.** Enter your Apple Account email and an [Apple app-specific password](https://support.apple.com/fr-fr/102654). Existing installations with both `ICLOUD_EMAIL` and `ICLOUD_PASSWORD` continue to use iCloud until a connection is selected in Settings.
- **Google Agenda.** Authorize read-only access in Google and choose the calendar to sync. The app requests access to list calendars and read events. It syncs the selected calendar only.
- **Switching providers.** Each workspace retains one connection for Apple and one for Google. In **Réglages**, use **Activer Apple iCloud** or **Activer Google Agenda** to reuse a saved connection. One source is active at a time. After a successful read, the app replaces both calendar caches and invalidates older billing selections. Students, archived invoices, invoice numbers and billed-event history stay in the workspace database.

Credentials entered in Settings and Google tokens are encrypted in the server database. Keep `SECRET_KEY` private and persistent. You can set a separate persistent `CALENDAR_ENCRYPTION_SECRET` to decouple calendar encryption from Flask sessions. If the encryption secret changes, reconnect the calendar. The local server omits query strings from access logs. For any custom access log on a hosted instance, use a format that also omits query strings.

### First Google Calendar test on a Mac

1. In Google Calendar, create **AgendaToBill – Test** and add a timed event that has already ended, such as **Cours Camille Martin**.
2. In [Google Cloud Console](https://console.cloud.google.com/), create or select a project and enable the **Google Calendar API**. In **Google Auth Platform**, complete **Branding**, choose **External** and keep the app in **Testing** under **Audience**, then add your Google account to **Test users**. Under **Data Access**, add the two scopes below. [Google Calendar setup](https://developers.google.com/workspace/calendar/api/quickstart/python)

   ```text
   https://www.googleapis.com/auth/calendar.calendarlist.readonly
   https://www.googleapis.com/auth/calendar.events.readonly
   ```

3. In **Google Auth Platform → Clients**, create a **Web application** OAuth client. Add exactly `http://localhost:5001/settings/calendar/google/callback` under **Authorized redirect URIs**. Copy the client ID and secret. [Google web server OAuth](https://developers.google.com/identity/protocols/oauth2/web-server)
4. From the AgendaToBill repository on your Mac, prepare an isolated local copy. Its SQLite database and `.env` live under the Git-ignored `data/` directory.

   ```sh
   .venv/bin/python -m pip install -r requirements.txt
   mkdir -p data
   test_dir=$(mktemp -d "$PWD/data/calendar-test.XXXXXX")
   cp -R app.py agendatobill templates static "$test_dir/"
   cd "$test_dir"
   touch .env
   chmod 600 .env
   ../../.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))'
   nano .env
   ```

5. In that copy’s `.env`, enter the OAuth values, paste the random secret generated in the previous step, and choose a local sign-in password.

   ```dotenv
   APP_USERNAME=Local Admin
   APP_PASSWORD=your-local-password
   SECRET_KEY=your-generated-secret
   GOOGLE_CLIENT_ID=your-oauth-client-id
   GOOGLE_CLIENT_SECRET=your-oauth-client-secret
   GOOGLE_REDIRECT_URI=http://localhost:5001/settings/calendar/google/callback
   ```

6. Launch `env -i PATH="$PATH" ../../.venv/bin/python app.py` from the isolated copy. Open **http://localhost:5001**, sign in, click **Connecter Google Agenda**, approve read access and select **AgendaToBill – Test**. The event appears in **Agenda**. To test billing, create the **Camille Martin** record and set a rate under **Clients**, then select the event under **Factures**.

Google refresh tokens for an external app in Testing expire after seven days with these scopes. Reconnect from **Réglages** when needed. [Google OAuth token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)

### Run the isolated local test profile

When a test profile has been prepared, its sign-in details and calendar settings are in `data/agenda-test/.env`. Add the Google OAuth client ID and secret there to connect a real test calendar. Connect Apple iCloud and Google Agenda once from **Réglages**, then switch between saved connections using the activation buttons.

```sh
env -i PATH="$PATH" AGENDA_ENV_FILE=data/agenda-test/.env .venv/bin/python app.py
```

Run this command from the repository root and open **http://localhost:5001**. The test profile uses `data/agenda-test/test.sqlite3` and its own session secret.

## Enable both profiles on one Render service

The public URL opens Simon's login, with a link to Jean-Michel's login at `/jean-michel/login`. Each workspace has its own clients, billing history, archived PDFs, invoice counter, saved calendar connections and session. Simon's existing `APP_USERNAME`, `APP_PASSWORD`, `SECRET_KEY` and `DATABASE_URL` continue to configure the main workspace.

Create a separate persistent database for Jean-Michel. In the Render service's **Environment** settings, add the following variables together, then redeploy the service. Enter secret values directly in Render. [Render environment settings](https://render.com/docs/configure-environment-variables)

- `JEAN_MICHEL_DATABASE_URL` sets the connection string for Jean-Michel's dedicated database. The application rejects a database that is already assigned to Simon.
- `JEAN_MICHEL_SECRET_KEY` sets a persistent session and calendar encryption key for Jean-Michel. Generate a separate key with `python -c 'import secrets; print(secrets.token_hex(32))'`.
- `JEAN_MICHEL_APP_PASSWORD` sets Jean-Michel's application password. `JEAN_MICHEL_APP_USERNAME` is optional and defaults to `Jean-Michel Dusserre`.

Set `INVOICE_ISSUER_NAME` and `INVOICE_ISSUER_SIREN` for Simon and `JEAN_MICHEL_INVOICE_ISSUER_NAME` and `JEAN_MICHEL_INVOICE_ISSUER_SIREN` for Jean-Michel. These values appear on newly issued invoices. Each workspace needs both values to issue an invoice when both workspaces are enabled. Use `INVOICE_REGISTRATION_NOTE` and `INVOICE_VAT_NOTE` (with the `JEAN_MICHEL_` prefix for the second workspace) for any applicable wording. Existing PDF archives are kept as issued.

Jean-Michel can connect iCloud from **Réglages**. To enable Google for his workspace, set its OAuth client values as `JEAN_MICHEL_GOOGLE_CLIENT_ID` and `JEAN_MICHEL_GOOGLE_CLIENT_SECRET`. Register the appropriate HTTPS callbacks with Google and save the exact URLs in Render.

- Google Calendar uses `JEAN_MICHEL_GOOGLE_REDIRECT_URI`, with the path `/jean-michel/settings/calendar/google/callback`.
- Google sign-in uses `JEAN_MICHEL_GOOGLE_SIGN_IN_REDIRECT_URI`, with the path `/jean-michel/login/google/callback`. Set `JEAN_MICHEL_GOOGLE_SIGN_IN_EMAIL` to the authorized Google address.

The second profile is optional. Its database starts empty unless you supply one containing its own data. Moving records from the local SQLite test profile to a hosted database is a separate operation.

### Reset Jean-Michel’s workspace

Run the command from the repository root with the project virtual environment active. It reads `JEAN_MICHEL_DATABASE_URL` from the process environment. The database must already contain the `jean-michel` ownership marker. In Bash or Zsh, enter the URL without putting it in your shell history.

```sh
printf 'Jean-Michel database URL: '
IFS= read -rs JEAN_MICHEL_DATABASE_URL
printf '\n'
export JEAN_MICHEL_DATABASE_URL
python scripts/reset_jean_michel.py
```

The preview displays the target project and row counts. Before applying the reset, stop processes that can write to this workspace and back up the intended database. For Supabase, take the host, port, user and database name from **Connect** in Jean-Michel’s project. Use the direct connection or the session pooler on an IPv4-only network. Use a `pg_dump` client at least as recent as the server and enter the database password at its prompt. [Supabase connection options](https://supabase.com/docs/guides/database/connecting-to-postgres) · [PostgreSQL backup documentation](https://www.postgresql.org/docs/current/app-pgdump.html)

```sh
umask 077
mkdir -p data
backup_dir=$(mktemp -d data/jean-michel-backup.XXXXXX)
PGSSLMODE=require pg_dump --host YOUR_HOST --port YOUR_PORT --username YOUR_USER \
  --dbname YOUR_DATABASE --password --format=custom --file "$backup_dir/before-reset.dump"
pg_restore --list "$backup_dir/before-reset.dump"
```

For SQLite, open the target file with `sqlite3` and use `.backup` to copy it to a new file under `data/`. Keep backups private because they contain workspace data. [SQLite backup command](https://www.sqlite.org/cli.html)

Once you have checked the backup and the preview shows the intended project, apply the reset and type `JEAN-MICHEL` at the confirmation prompt.

```sh
python scripts/reset_jean_michel.py --apply
unset JEAN_MICHEL_DATABASE_URL
```

The reset removes clients, PDF archives, billing history, the invoice counter, calendar connections, and the workspace cache in one transaction. The schema and ownership marker are preserved. Restart the application to initialize an empty calendar state, then reconnect the agenda if needed. The next invoice starts at the configured initial number.

## Find the code you want to change

- [app.py](app.py) owns the Flask routes, sign-in and CSRF checks. [google_sign_in.py](agendatobill/google_sign_in.py) validates Google identities and links the authorized address to the local profile.
- [templates/](templates/) holds the Jinja HTML. Edit `invoices.html` for the Factures page, `agenda.html` for the calendar, `clients.html` for student records and `login.html` for sign-in. The shared menu is in `base.html`. Page styles and scripts are in [static/](static/).
- [calendar_settings.py](agendatobill/calendar_settings.py) handles the connection forms and Google OAuth callback. [calendar_sources.py](agendatobill/calendar_sources.py) stores the active source and updates the calendar and billing caches. The provider readers are [calendar_sync.py](agendatobill/calendar_sync.py) for iCloud and [google_calendar.py](agendatobill/google_calendar.py) for Google.
- [billing.py](agendatobill/billing.py) handles student matching, Paris time, recurring events and invoice filenames. A title such as `Cours Camille Martin` matches a student record named `Camille Martin`. Unknown or ambiguous names require a matching record before invoicing.
- [pdf_generator.py](agendatobill/pdf_generator.py) generates PDF invoices, assigns numbers and updates the monthly summary. Edit `generate_pdf_invoice()` to change the PDF wording or issuer details.
- [models.py](agendatobill/models.py) defines how students, invoices, billed lessons and the calendar cache are stored. [database.py](agendatobill/database.py) chooses the database, prepares its schema and imports legacy files at startup.

### Interface and design system

The interface uses Flask and Jinja for the first render, with native JavaScript for interactions. Each page keeps its existing Flask endpoints, workspace URLs and form validation. The Render build continues to install Python dependencies and serve static files without a frontend build step.

- [tokens.css](static/tokens.css) defines semantic colors, type, spacing, radii, shadows and motion. [app.css](static/app.css) defines the shared buttons, fields, panels, tables and responsive layouts. [templates/_ui.html](templates/_ui.html) contains shared markup, and [icons.svg](static/icons.svg) is the local icon sprite.
- [base.html](templates/base.html) provides a collapsible desktop navigation, a bottom navigation on phones and the active workspace. [shell.js](static/shell.js) handles theme preferences, dismissible messages and quick access with Cmd/Ctrl + K. Light, dark and system preferences are saved in the current browser. Reduced motion follows the operating system preference.
- **Factures** shows the amount billed for the current month using the existing summary by lesson date, the billing queue, calendar changes and archived documents. The six-month chart appears when the summary contains data. Its values describe invoiced amounts, independently of payment status. The server still checks the calendar revision and calculates the final invoice.
- **Agenda** uses a month grid on larger screens and a dated list on phones. **Clients** keeps the existing save route in a side panel. **Réglages** shows the active source and saved connections. The login page uses the same design system and keeps workspace switching and Google sign-in.

To trace invoice generation, follow the `/generate` route in `app.py` to `process_events()` in `pdf_generator.py`. Each invoice and its billed-event marker are committed together. On **Factures**, use **Associer ou créer un client** when a course title has no unique match. Choose an existing record or create one with the same fields as **Clients**. Both actions return to the course for review. The choice is saved for that occurrence, and invoicing uses the selected record’s current rate.

### Calendar verification and historical invoices

Invoice selections are checked against a complete read of the active calendar before issuing. An empty successful read clears the calendar. A failed or partial read keeps the last agenda for reference and blocks invoicing until a complete read succeeds.

The billing key includes the provider, calendar, and event identity. Recurring lessons use their original occurrence identifier after a move. [Google Calendar recurring events](https://developers.google.com/workspace/calendar/api/guides/recurringevents) · [iCalendar RECURRENCE-ID](https://www.rfc-editor.org/rfc/rfc5545.html#section-3.8.4.4)

For older invoices, the app records a separate automatic link when the old start, end and normalized title identify one occurrence in a complete snapshot of the active calendar. The database retains the existing event keys, invoice numbers, filenames and PDF bytes. When a lesson has a disputed exact match or an unlinked historical PDF may belong to the same student or billing recipient, **Factures** blocks issuance and shows the PDFs to review. An archive with no usable name is also shown for review. A historical billing marker with a disputed match and no PDF stays blocked.

Open the proposed PDFs, then choose **Lier cette facture au cours** or **Confirmer qu’il s’agit d’un autre cours**. A link preserves the original invoice and prevents reissuing. A confirmation marks the displayed invoices as distinct for that occurrence. The lesson then returns to the billing list for normal validation. A renamed or recreated event can still require manual archive comparison if both the provider identity and the available client information have changed.

### Rescheduled and cancelled lessons

After a schedule change, refresh **Factures** to see completed, unbilled lessons in **À facturer** with their current hours. A changed schedule, a postponement or a removed lesson invalidates an older selection. Future lessons enter the queue once they have ended.

**À vérifier** shows differences in the printed lesson date or duration, along with confirmed cancellations and the original PDF. Time changes within the same Paris calendar day do not produce an alert when the printed duration is unchanged. For historical invoices, the app reads the original date and duration from the PDF where possible and labels missing values as unavailable. Archives are available in the document library.

Use **Corriger la facture** to review the new duration and the proposed amount. The same calculation runs at issuance using the original hourly rate and the exact revised duration. For older invoices, the app only proposes a total if the archived data determines it to the cent. Enter the amount explicitly when no proposal is available, or choose **Saisir un autre montant** to override a proposal. Select the payment status and confirm the correction. An unpaid invoice receives a numbered replacement. A paid or partly paid invoice receives a numbered full credit and a new invoice. The archive keeps the original PDF and links it to the correction. The lesson and the billing summary use the new invoice. **Non** returns to the invoice list. A confirmed cancellation still offers a credit preview. [French public service guidance on invoice corrections](https://entreprendre.service-public.gouv.fr/vosdroits/F23208?lang=fr)

After a complete read, a recently tracked billed occurrence missing from the date query is checked by its provider identifier. The app flags explicit cancellations, excluded recurring instances and confirmed deletions. A failed or partial read, or a gap in the date window, leaves the last confirmed state in place. A lesson that disappeared before it could be tracked still needs manual archive review.

If issuing succeeds and the URSSAF summary update fails, the page displays both the success and a separate warning. Use **Recalculer le récapitulatif URSSAF** in the archives to rebuild the summary from the stored PDFs.

Use English for developer documentation, comments and docstrings. Keep customer-facing text in French.

## Configuration and data

- **Sign-in and sessions.** `APP_USERNAME` and `APP_PASSWORD` protect the app. Set a persistent, private `SECRET_KEY` for an installation that needs sessions to survive restarts. The app generates a key for the current process when the setting is empty.
- **Calendar window.** By default the sync looks back 120 days and ahead 62 days. Set `SYNC_START_DATE` to a Paris calendar date in `YYYY-MM-DD` format to replace the look-back boundary.
- **Database.** `AGENDA_DATABASE_URL` takes precedence over `DATABASE_URL`. If both are blank, the app uses SQLite at `data/local.db`. The app loads `.env` from the repository root unless `AGENDA_ENV_FILE` points to another file. Values from the selected file override matching environment variables.
- **Legacy files.** `AGENDA_DATA_DIR` and `AGENDA_INVOICE_DIR` default to `data/` and `factures/`. At startup, the app can import historical client records, calendar snapshots and PDFs from these directories. Archive files are imported only while the archive is empty and the counter has never been initialized. New invoices and sync results are stored in the database.
- **Invoice numbering.** The app assigns a number at issuance and preserves archived PDF bytes, filenames and numbers at startup. The database counter starts after the highest verified archived invoice number, or at `STARTING_INVOICE_NUMBER` when the archive is empty. The setting defaults to `1`. Deleting an invoice leaves its number reserved. If the archive cannot be verified when the counter is first needed, the app identifies the invoice and blocks issuance and PDF deletion until review. Archive corrections are handled separately.
- **Monthly summary.** The summary groups invoices by lesson date and does not track receipt of payment.

Git ignores `.env`, the default data directory and legacy invoice files. On Render, set the private values in the service environment. [render.yaml](render.yaml) specifies Gunicorn's `app:app` entry point and the `DATABASE_URL` setting for a persistent PostgreSQL database such as Supabase.

## Run the checks

```sh
python -m unittest discover -s tests -v
```

The tests cover student matching, dates, recurrence, PDF generation and Flask pages. They use sample data and an isolated SQLite database. For a live connection check, run `python scripts/test_caldav.py` after configuring iCloud. This diagnostic connects to the configured account and prints calendar names and matching events to the terminal.


# Jean-Michel Dusserre · SQLite local
env -i PATH="$PATH" AGENDA_ENV_FILE=data/agenda-test/.env .venv/bin/python app.py

# Simon Granger · Supabase
env -i PATH="$PATH" AGENDA_ENV_FILE=.env .venv/bin/python app.py
