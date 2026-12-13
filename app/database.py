"""
Database configuration and session management for UrbanFix.

Uses SQLite via SQLAlchemy so the project runs locally with zero external
database setup.
"""

from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# Resolve the SQLite database file inside the backend/ directory
BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_PATH = BASE_DIR / "urbanfix.db"
SQLALCHEMY_DATABASE_URL = f"sqlite:///{DATABASE_PATH.as_posix()}"

# check_same_thread=False is required by SQLite when used across FastAPI threads
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
)


@event.listens_for(engine, "connect")
def _enable_sqlite_foreign_keys(connection, _record) -> None:
    """Make declared SQLite foreign-key constraints effective per connection."""
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


# Factory for per-request database sessions
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Base class that all SQLAlchemy ORM models will inherit from
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """
    FastAPI dependency that provides a SQLAlchemy database session
    and closes it automatically after the request completes.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """
    Create tables for a new SQLite database and validate an existing schema.

    Import SQLAlchemy model modules here before calling create_all()
    so SQLAlchemy discovers every table definition.
    """
    from app.models import AuditLog, Issue, IssueVote, Photo, User  # noqa: F401

    if DATABASE_PATH.exists():
        inspector = inspect(engine)
        existing_tables = set(inspector.get_table_names())
        required_tables = set(Base.metadata.tables)
        missing_tables = sorted(required_tables - existing_tables)
        if missing_tables:
            raise RuntimeError(
                "Existing UrbanFix database is missing tables "
                f"{', '.join(missing_tables)}. Apply the documented migrations; "
                "the API will not create or alter an existing database schema."
            )

        existing_issue_columns = {
            column["name"] for column in inspector.get_columns("issues")
        }
        missing_issue_columns = sorted(
            set(Issue.__table__.columns.keys()) - existing_issue_columns
        )
        if missing_issue_columns:
            raise RuntimeError(
                "Existing UrbanFix database is missing issue columns "
                f"{', '.join(missing_issue_columns)}. Stop the API and apply "
                "the documented migrations before restarting."
            )
        return

    Base.metadata.create_all(bind=engine)
