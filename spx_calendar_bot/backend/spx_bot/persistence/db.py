"""
Database connection (SQLAlchemy 2.0).

Default: one SQLite file, backend/data/paper_trading.db. Set DATABASE_URL (environment or .env) or
`account.database_url` in the config to use another database, e.g.

    postgresql+psycopg://user:pass@host/spxbot      (pip install "psycopg[binary]")
    mysql+pymysql://user:pass@host/spxbot           (pip install pymysql)

The models only use portable column types (Integer, String, Numeric, DateTime, Date, Boolean, JSON),
so the same code runs on all three. Tables are created on first use (Base.metadata.create_all).
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from spx_bot.core.config import PROJECT_ROOT

DEFAULT_DB_FILE = PROJECT_ROOT / "data" / "paper_trading.db"


class Base(DeclarativeBase):
    pass


def default_url(configured: Optional[str] = None) -> str:
    """DATABASE_URL (env) > config value > backend/data/paper_trading.db."""
    url = os.getenv("DATABASE_URL") or configured
    if url:
        return url
    return f"sqlite:///{DEFAULT_DB_FILE.as_posix()}"


def _make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        path = url.split("sqlite:///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(eng, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")     # readers (API) never block the writer (bot)
            cur.execute("PRAGMA synchronous=FULL")     # a committed trade survives a power cut
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
        return eng
    return create_engine(url, pool_pre_ping=True)


class Database:
    """Engine + session factory. Use `with db.tx() as s:` for one atomic transaction."""

    def __init__(self, url: Optional[str] = None):
        from spx_bot.persistence import models  # noqa: F401  (register tables)
        self.url = url or default_url()
        self.engine = _make_engine(self.url)
        Base.metadata.create_all(self.engine)
        self.migrated = _add_missing_columns(self.engine)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def tx(self) -> Iterator[Session]:
        """Commit everything in the block together, or nothing (rollback on any error)."""
        s = self.Session()
        try:
            yield s
            s.commit()
        except BaseException:
            s.rollback()
            raise
        finally:
            s.close()

    @contextmanager
    def read(self) -> Iterator[Session]:
        s = self.Session()
        try:
            yield s
        finally:
            s.close()

    def dispose(self) -> None:
        self.engine.dispose()

    @property
    def description(self) -> str:
        if self.url.startswith("sqlite:///"):
            return f"SQLite file {self.url[len('sqlite:///'):]}"
        return self.url.split("@")[-1]            # never show credentials


def _add_missing_columns(engine: Engine) -> list:
    """Tiny forward-only migration: columns added to the models after a database was created are
    added with ALTER TABLE (all such columns are nullable). Existing data is never changed."""
    from sqlalchemy import inspect, text
    added = []
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    ddl = col.type.compile(dialect=engine.dialect)
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {ddl}'))
                    added.append(f"{table.name}.{col.name}")
    return added


_DATABASES: dict = {}


def get_database(configured_url: Optional[str] = None) -> Database:
    """One shared Database per URL for this process (API + bot thread)."""
    url = default_url(configured_url)
    if url not in _DATABASES:
        _DATABASES[url] = Database(url)
    return _DATABASES[url]
