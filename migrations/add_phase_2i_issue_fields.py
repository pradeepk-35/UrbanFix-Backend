"""Safely add the Phase 2I verification and assignment columns to SQLite."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Optional

DATABASE_PATH = Path(__file__).resolve().parents[1] / "urbanfix.db"

TARGET_TICKET_ID = "UF-20261213-JNJS"
NEW_COLUMNS = {
    "verified_by_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
    "verified_at": "DATETIME",
    "verification_notes": "TEXT",
    "assigned_to_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
    "assigned_crew": "VARCHAR(255)",
    "assigned_by_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
    "assigned_at": "DATETIME",
    "assignment_notes": "TEXT",
    "reassigned_at": "DATETIME",
}


def _create_backup(database_path: Path, backup_path: Optional[Path] = None) -> Path:
    if not database_path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {database_path}")
    if backup_path is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = database_path.with_name(
            f"{database_path.name}.phase2i-{timestamp}.bak"
        )
    if backup_path.exists():
        raise FileExistsError(f"Refusing to overwrite database backup: {backup_path}")

    with closing(sqlite3.connect(str(database_path), timeout=30)) as source:
        with closing(sqlite3.connect(str(backup_path), timeout=30)) as destination:
            source.backup(destination)
    return backup_path


def migrate(
    database_path: Path = DATABASE_PATH,
    backup_path: Optional[Path] = None,
) -> tuple[Path, tuple[str, ...]]:
    """Back up the database, add only absent columns, and verify preservation."""
    database_path = Path(database_path)
    backup_path = _create_backup(database_path, backup_path)

    with closing(sqlite3.connect(str(database_path), timeout=30)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")

        try:
            original_columns = tuple(
                row["name"] for row in connection.execute("PRAGMA table_info(issues)")
            )
            if not original_columns:
                raise RuntimeError("The issues table does not exist.")

            target_before = connection.execute(
                "SELECT * FROM issues WHERE ticket_id = ?",
                (TARGET_TICKET_ID,),
            ).fetchone()
            if target_before is None:
                raise RuntimeError(f"Required ticket {TARGET_TICKET_ID} was not found.")
            original_target = tuple(target_before[column] for column in original_columns)

            existing_columns = set(original_columns)
            added_columns = []
            for name, definition in NEW_COLUMNS.items():
                if name in existing_columns:
                    continue
                connection.execute(
                    f"ALTER TABLE issues ADD COLUMN {name} {definition}"
                )
                added_columns.append(name)

            target_after = connection.execute(
                f"SELECT {', '.join(original_columns)} FROM issues WHERE ticket_id = ?",
                (TARGET_TICKET_ID,),
            ).fetchone()
            if target_after is None or tuple(target_after) != original_target:
                raise RuntimeError(
                    f"Ticket {TARGET_TICKET_ID} changed during the migration."
                )

            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"SQLite integrity check failed: {integrity}")
            foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_key_errors:
                raise RuntimeError(
                    f"SQLite foreign key check failed: {foreign_key_errors!r}"
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        final_integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if final_integrity != "ok":
            raise RuntimeError(f"SQLite integrity check failed after commit: {final_integrity}")

    return backup_path, tuple(added_columns)


if __name__ == "__main__":
    backup, columns = migrate()
    print(f"Database backup: {backup}")
    print(f"Columns added: {', '.join(columns) if columns else 'none (already migrated)'}")
    print(f"Preserved ticket: {TARGET_TICKET_ID}")
