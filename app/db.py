"""SQLite connection management and schema initialisation."""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import current_app, g

from . import holm_index

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "noise_trial.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def resolve_db_path():
    return os.environ.get("NOISE_DB_PATH") or str(DEFAULT_DB_PATH)


def get_db():
    if "db" not in g:
        db_path = current_app.config["DB_PATH"]
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # WAL + busy timeout make the two gunicorn workers share the file safely.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        g.db = conn
    return g.db


def close_db(exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(db_path=None):
    """Create tables if they do not exist and migrate older databases.

    Existing databases keep their data: the new query-index tables are added
    by the schema script and then built from the current ``segments`` and
    ``withdrawals`` contents (idempotent, one transaction).
    """
    db_path = db_path or resolve_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")  # two workers may start together
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.commit()
        holm_index.ensure_index(conn)  # builds inside its own transaction
    finally:
        conn.close()


@contextmanager
def read_snapshot(conn):
    """Run the wrapped SELECTs against one committed snapshot.

    Sheet queries must observe a single committed state even if a withdrawal
    commits concurrently in another connection; an explicit read transaction
    (WAL snapshot) guarantees that.
    """
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def reset_db(db_path=None):
    """Delete all data and recreate the schema (used by the CLI and tests)."""
    db_path = db_path or resolve_db_path()
    path = Path(db_path)
    if path.exists():
        path.unlink()
    init_db(db_path)


def init_app(app):
    app.config.setdefault("DB_PATH", resolve_db_path())
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db(app.config["DB_PATH"])
