"""Database: SQLite through SQLAlchemy 2.0, WAL mode, numbered migrations.

Schema changes are migrations in MIGRATIONS (append only). `init_db()` creates the tables of the
current models and then applies every migration above the stored version, so an old database
upgrades in place. Keep migrations small and idempotent.
"""
from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings
from .log import get_logger

log = get_logger("db")


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_Session: sessionmaker[Session] | None = None

# (version, description, sql statements or callable)
MIGRATIONS: list[tuple[int, str, list[str] | Callable[[Session], None]]] = [
    (1, "initial schema", []),
    (2, "settings, alert_states, maintenance tables (created by create_all)", []),
    (3, "action_log table (created by create_all)", []),
    (4, "gateways table (created by create_all)", []),
    (5, "configs, config_samples, subscriptions tables (created by create_all)", []),
    (6, "panels table (created by create_all)", []),
    (7, "servers.extra column", lambda db: _add_column(db, "servers", "extra", "JSON DEFAULT '{}'")),
    (8, "configs.meta column", lambda db: _add_column(db, "configs", "meta", "JSON DEFAULT '{}'")),
    (9, "subscriptions.excluded column", lambda db: _add_column(db, "subscriptions", "excluded", "JSON DEFAULT '[]'")),
    (10, "alert_states flapping guard columns", lambda db: [_add_column(db, "alert_states", c, "INTEGER DEFAULT 0") for c in ("flips", "flap_since", "quiet_until")]),
    (11, "repair_cases table (created by create_all)", []),
    (12, "jobs.last_failure / last_failure_at columns", lambda db: [_add_column(db, "jobs", "last_failure", "VARCHAR(300) DEFAULT ''"), _add_column(db, "jobs", "last_failure_at", "INTEGER DEFAULT 0")]),
    (13, "api_tokens table (created by create_all)", []),
    (14, "outbound_configs table (created by create_all)", []),
    (15, "outbound_hubs table (created by create_all)", []),
    (16, "profiles table (created by create_all)", []),
    (17, "profiles.tag column + a profile for every node of a connected PasarGuard panel", lambda db: [_add_column(db, "profiles", "tag", "VARCHAR(40)"), _auto_nodes(db)]),
    (18, "the category PasarGuard is called PasarGuard Nodes", lambda db: _rename_pg_tag(db)),
    (19, "the category PasarGuard Nodes is called PasarGuard again (one PasarGuard profile)", lambda db: _rename_nodes_tag(db)),
    (20, "cfg_meters, cfg_buckets tables (created by create_all)", []),
    (21, "user_watches, user_watch_samples tables (created by create_all)", []),
    (22, "panels.host_server_id column (the server that runs a PasarGuard panel, chosen by the owner)", lambda db: _add_column(db, "panels", "host_server_id", "INTEGER")),
    (23, "commander_runs table (created by create_all)", []),
    (24, "field_runs table (created by create_all)", []),
    (25, "events: outcome / detail / actor / op columns - the permanent log (failed and unfinished operations, errors, who did it)", lambda db: _events_log_columns(db)),
    (26, "settings_rev: the database counts every change of a settings document (a trigger), so a parsed document can be kept until it really changes", lambda db: _settings_rev(db)),
    (27, "watch_hours, watch_cuts tables - the meter of the watchdogs (created by create_all)", []),
]


SETTINGS_REV_SQL = (
    "CREATE TABLE IF NOT EXISTS settings_rev (key VARCHAR(32) NOT NULL PRIMARY KEY, rev INTEGER NOT NULL DEFAULT 0)",
    "CREATE TRIGGER IF NOT EXISTS settings_rev_ins AFTER INSERT ON settings BEGIN INSERT OR IGNORE INTO settings_rev (key, rev) VALUES (NEW.key, 0); UPDATE settings_rev SET rev = rev + 1 WHERE key = NEW.key; END",
    "CREATE TRIGGER IF NOT EXISTS settings_rev_upd AFTER UPDATE ON settings BEGIN INSERT OR IGNORE INTO settings_rev (key, rev) VALUES (NEW.key, 0); UPDATE settings_rev SET rev = rev + 1 WHERE key = NEW.key; END",
    "CREATE TRIGGER IF NOT EXISTS settings_rev_del AFTER DELETE ON settings BEGIN INSERT OR IGNORE INTO settings_rev (key, rev) VALUES (OLD.key, 0); UPDATE settings_rev SET rev = rev + 1 WHERE key = OLD.key; END",
)


def _settings_rev(db: Session) -> None:
    """Every write of a row of `settings` - by `settings.put`, by a restore, by another process - raises the number of its key in `settings_rev`. `settings.peek` asks for that number (a few microseconds)
    instead of parsing a 2 MB document again to learn that nothing changed."""
    for stmt in SETTINGS_REV_SQL:
        db.execute(text(stmt))


def _events_log_columns(db: Session) -> None:
    """The log keeps every row for ever and is searched by category, so the columns it is read by are added to the old table, with the index of the category."""
    for col, ddl in (("outcome", "VARCHAR(12) DEFAULT ''"), ("detail", "TEXT DEFAULT ''"), ("actor", "VARCHAR(40) DEFAULT ''"), ("op", "VARCHAR(64) DEFAULT ''")):
        _add_column(db, "events", col, ddl)

    db.execute(text("CREATE INDEX IF NOT EXISTS ix_events_domain_id ON events (domain, id)"))


def _auto_nodes(db: Session) -> None:
    from .services import profiles

    n = profiles.auto_all(db)
    log.info("profiles: %s node%s of the connected PasarGuard panels put on the Lab page", n, "" if n == 1 else "s")


def _rename_pg_tag(db: Session) -> None:
    from .services import profiles

    profiles.rename_old_tag(db)


def _rename_nodes_tag(db: Session) -> None:
    from .services import profiles

    n = profiles.rename_nodes_tag(db)
    log.info("profiles: %s profile%s moved from PasarGuard Nodes to PasarGuard", n, "" if n == 1 else "s")


def _add_column(db: Session, table: str, column: str, ddl: str) -> None:
    """ALTER TABLE ... ADD COLUMN unless create_all already made it (fresh databases)."""
    have = {row[1] for row in db.execute(text(f"PRAGMA table_info({table})"))}

    if column not in have:
        db.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


_GENERATION = 0          # raised every time an engine is made (a test makes a new database under the same file name): what a cache of database content is keyed on


def generation() -> int:
    """Which engine (database) is open now: a cache of what was read from the database is only good for this number."""
    engine()
    return _GENERATION


def engine() -> Engine:
    global _engine, _Session, _GENERATION

    if _engine is None:
        _GENERATION += 1
        s = get_settings()
        s.data_dir.mkdir(parents=True, exist_ok=True)
        # the pool: ~20 job threads, the page requests (a pool of 40) and the pools inside the jobs all ask for a connection; SQLAlchemy's default (5 + 10 overflow) made the 16th wait 30 s and then fail
        _engine = create_engine(s.db_url, connect_args={"check_same_thread": False, "timeout": 30}, future=True, pool_size=20, max_overflow=40, pool_timeout=30,
                                hide_parameters=True)          # a failed statement printed its VALUES into the log: for `UPDATE settings SET value=?` that is the whole document - a bot token, an AI key, the license token

        @event.listens_for(_engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        _Session = sessionmaker(bind=_engine, expire_on_commit=False, future=True)

    return _engine


SLOW_SESSION = 8.0          # seconds a session may stay open before the log says so (the busy timeout of SQLite is 30 s)


def _opened_at() -> str:
    """"file:line function" of the code that opened the session (two frames up: the context manager's own)."""
    try:
        f = sys._getframe(3)
        return f"{Path(f.f_code.co_filename).name}:{f.f_lineno} {f.f_code.co_name}"
    except ValueError:
        return "?"


@contextmanager
def session() -> Iterator[Session]:
    """`with session() as db:` - commits on success, rolls back on error."""
    engine()
    assert _Session is not None
    db = _Session()
    t0 = time.monotonic()
    where = _opened_at()

    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        held = time.monotonic() - t0

        if held > SLOW_SESSION:      # (a connection - and, after a first write, the one write lock of SQLite - kept this long is how every other thread ends in "database is locked": the log now says WHO)
            log.warning("a database session was held for %.1f s (thread %s, opened at %s)", held, threading.current_thread().name, where)


def init_db() -> int:
    """Create tables, apply migrations. Returns the schema version."""
    from . import models  # noqa: F401  (registers the tables)
    from .services import oplog

    oplog.install()          # every run of the panel (repair, build, test ...) is written to the log when it starts, ends or fails

    e = engine()
    Base.metadata.create_all(e)

    with e.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"))
        row = conn.execute(text("SELECT MAX(version) FROM schema_version")).scalar()
        current = int(row or 0)

    for version, desc, steps in MIGRATIONS:
        if version <= current:
            continue

        log.info("migration %s: %s", version, desc)

        with session() as db:
            if callable(steps):
                steps(db)
            else:
                for stmt in steps:
                    db.execute(text(stmt))

            db.execute(text("INSERT INTO schema_version (version) VALUES (:v)"), {"v": version})

        current = version

    return current


def reset_for_tests() -> None:
    """Forget the engine so a test can point data_dir somewhere else."""
    global _engine, _Session

    if _engine is not None:
        _engine.dispose()

    _engine = None
    _Session = None
