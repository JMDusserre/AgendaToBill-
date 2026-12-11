"""Preview or empty the AgendaToBill data in Jean-Michel's dedicated database."""

import argparse
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Table, create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agendatobill.models import WorkspaceOwner, db


DATABASE_VARIABLE = "JEAN_MICHEL_DATABASE_URL"
WORKSPACE = "jean-michel"
CONFIRMATION = "JEAN-MICHEL"
OWNER_TABLE = WorkspaceOwner.__table__
DATA_TABLES = tuple(table for table in reversed(db.metadata.sorted_tables) if table is not OWNER_TABLE)


class ResetError(Exception):
    """An expected refusal whose message is safe to show in the terminal."""


@dataclass(frozen=True)
class ResetPlan:
    project: str
    schema: str
    counts: dict[Table, int]


def configured_url(apply):
    value = os.environ.get(DATABASE_VARIABLE, "").strip()
    if not value:
        raise ResetError(f"La variable {DATABASE_VARIABLE} est obligatoire.")
    url = make_url(value)
    if url.drivername in {"postgres", "postgresql", "postgresql+psycopg", "postgresql+psycopg2"}:
        return url.set(drivername="postgresql+psycopg2")
    if url.drivername in {"sqlite", "sqlite+pysqlite"} and url.database and not url.query:
        path = Path(url.database).resolve()
        if not path.is_file():
            raise ResetError("L’URL SQLite doit désigner un fichier de base existant.")
        return url.set(database=path.as_uri(), query={"uri": "true", "mode": "rw" if apply else "ro"})
    raise ResetError("Utilise une URL PostgreSQL ou une URL SQLite vers un fichier existant.")


def project_label(connection, schema):
    if connection.dialect.name == "sqlite":
        databases = connection.exec_driver_sql("PRAGMA database_list")
        filename = next(Path(row.file).name for row in databases if row.name == schema)
        return f"SQLite {filename!r}"

    # Use the effective connection details because libpq can override URL fields.
    info = connection.connection.driver_connection.info
    host = info.host or ""
    direct = re.fullmatch(r"db\.([a-z0-9]{20})\.supabase\.co", host)
    if direct:
        return f"Supabase {direct[1]}"
    if host.endswith(".pooler.supabase.com"):
        reference = (info.user or "").rpartition(".")[2]
        if re.fullmatch(r"[a-z0-9]{20}", reference):
            return f"Supabase {reference}"
    database = info.dbname or ""
    server = host if re.fullmatch(r"[a-zA-Z0-9.:-]+", host) else "local"
    return f"PostgreSQL {database!r} sur {server}"


def verify_owner(connection, *, lock=False):
    statement = select(OWNER_TABLE.c.workspace).where(OWNER_TABLE.c.id == 1)
    if lock:
        statement = statement.with_for_update()
    workspace = connection.execute(statement).scalar_one_or_none()
    if workspace is None:
        raise ResetError("Le marqueur d’appartenance à l’espace Jean-Michel est absent.")
    if workspace != WORKSPACE:
        raise ResetError("La base appartient à un autre espace. Remise à zéro refusée.")


def qualified_tables(connection, schema, tables):
    preparer = connection.dialect.identifier_preparer
    return ", ".join(f"ONLY {preparer.quote_schema(schema)}.{preparer.quote(table.name)}" for table in tables)


def plan_reset(connection, *, lock=False):
    sqlite = connection.dialect.name == "sqlite"
    if lock and sqlite:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif not sqlite and not lock:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    if not sqlite:
        # Fail if the role would count only a policy-filtered subset of the rows.
        connection.exec_driver_sql("SET LOCAL row_security = off")

    schema = "main" if sqlite else connection.scalar(text("SELECT current_schema()"))
    if schema is None:
        raise ResetError("Le schéma de l’espace Jean-Michel est introuvable.")
    connection.execution_options(schema_translate_map={None: schema})
    existing = set(inspect(connection).get_table_names(schema=schema))
    if OWNER_TABLE.name not in existing:
        raise ResetError("Le marqueur d’appartenance à l’espace Jean-Michel est absent.")
    verify_owner(connection, lock=lock and not sqlite)

    tables = [table for table in DATA_TABLES if table.name in existing]
    if lock and not sqlite and tables:
        connection.exec_driver_sql(f"LOCK TABLE {qualified_tables(connection, schema, tables)} IN ACCESS EXCLUSIVE MODE")
    counts = {table: connection.scalar(select(func.count()).select_from(table)) for table in tables}
    return ResetPlan(project_label(connection, schema), schema, counts)


def clear_data(connection, plan):
    if not plan.counts:
        return
    if connection.dialect.name == "postgresql":
        # RESTRICT prevents a foreign key from extending the reset to another table.
        connection.exec_driver_sql(f"TRUNCATE TABLE {qualified_tables(connection, plan.schema, plan.counts)} RESTRICT")
        return

    allowed = {table.name for table in plan.counts}

    def authorize(action, table, column, schema, source):
        # Reject writes outside the app tables, including writes from triggers or foreign keys.
        if action in {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE}:
            if schema != plan.schema or table not in allowed:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    driver = connection.connection.driver_connection
    driver.set_authorizer(authorize)
    try:
        for table in plan.counts:
            connection.execute(table.delete())
    finally:
        driver.set_authorizer(None)


def run(apply):
    engine = create_engine(configured_url(apply), hide_parameters=True)
    try:
        with engine.connect() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("PRAGMA foreign_keys = ON")
                connection.rollback()
            with connection.begin():
                preview = plan_reset(connection)

            total = sum(preview.counts.values())
            print(f"Projet ciblé : {preview.project} (schéma {preview.schema!r})")
            print("Espace vérifié : Jean-Michel")
            for table, count in sorted(preview.counts.items(), key=lambda entry: entry[0].name):
                print(f"  {table.name} : {count}")
            print(f"Total à supprimer : {total} ligne(s)")
            if not apply:
                print("Simulation. Utilise --apply pour lancer la remise à zéro.")
                return

            if input(f"Saisis {CONFIRMATION} pour confirmer la suppression : ") != CONFIRMATION:
                raise ResetError("Confirmation incorrecte. Remise à zéro annulée.")
            with connection.begin():
                actual = plan_reset(connection, lock=True)
                if actual != preview:
                    raise ResetError("La cible ou le nombre de lignes a changé. Relance la simulation.")
                clear_data(connection, actual)
                verify_owner(connection)
            print(f"Remise à zéro terminée. {total} ligne(s) supprimée(s).")
    finally:
        engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Vider les données AgendaToBill de l’espace Jean-Michel.")
    parser.add_argument("--apply", action="store_true", help="Appliquer après saisie de JEAN-MICHEL.")
    args = parser.parse_args(argv)
    try:
        run(args.apply)
    except ResetError as error:
        print(error, file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Remise à zéro interrompue.", file=sys.stderr)
        return 1
    except (SQLAlchemyError, OSError, ValueError, ImportError):
        # Driver errors can contain credentials or connection strings.
        print("Impossible de terminer la commande. Vérifie l’URL, les droits et l’état de la base.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
