"""Opens the kit's SQLite database and applies the schema."""
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[2] / "assets" / "schema.sql"
SCHEMA_VERSION = "2"

# Changes to databases created by an earlier version. `create table if not
# exists` never alters a table that is already there, so each change to an
# existing table is listed here, keyed by the version it upgrades from.
MIGRATIONS = {
    "1": ["alter table actions add column step integer not null default 1"],
}


def now_iso(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id():
    return str(uuid.uuid4())


def connect(path):
    """One database for all lists and campaigns. Safe to call repeatedly."""
    connection = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("pragma foreign_keys = on")
    if str(path) != ":memory:":
        connection.execute("pragma journal_mode = wal")
    existing = connection.execute("select 1 from sqlite_master where type = 'table' and name = 'meta'").fetchone()
    version = connection.execute("select value from meta where key = 'schema_version'").fetchone()["value"] if existing else SCHEMA_VERSION
    connection.executescript(SCHEMA.read_text())
    _migrate(connection, version)
    return connection


def _migrate(connection, version):
    """Brings an older database up to SCHEMA_VERSION. Safe to run again after an interruption."""
    while version in MIGRATIONS:
        connection.execute("begin immediate")
        try:
            current = connection.execute("select value from meta where key = 'schema_version'").fetchone()
            if current and current["value"] == version:        # nobody else upgraded it meanwhile
                for statement in MIGRATIONS[version]:
                    connection.execute(statement)
            version = str(int(version) + 1)
            connection.execute(
                "insert into meta (key, value) values ('schema_version', ?) on conflict (key) do update set value = excluded.value "
                "where cast(excluded.value as integer) > cast(meta.value as integer)", (version,))
            connection.execute("commit")
        except Exception:
            connection.execute("rollback")
            raise
    connection.execute("insert or ignore into meta (key, value) values ('schema_version', ?)", (SCHEMA_VERSION,))


class transaction:
    """`with transaction(db):` takes the write lock up front, so two workers cannot interleave."""

    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        self.connection.execute("begin immediate")
        return self.connection

    def __exit__(self, kind, value, traceback):
        self.connection.execute("rollback" if kind else "commit")
        return False
