"""Safely migrate interaction and lifecycle fields used by the live frontend."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Optional

DATABASE_PATH = Path(__file__).resolve().parents[1] / "urbanfix.db"
TARGET_TICKET_ID = "UF-20261213-JNJS"
NEW_COLUMNS = {
    "upvotes": "INTEGER NOT NULL DEFAULT 0",
    "resolved_at": "DATETIME",
    "manually_escalated_at": "DATETIME",
}
VOTE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS issue_votes (
    issue_id INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (issue_id, user_id)
)
"""


def _create_backup(database_path: Path, backup_path: Optional[Path]) -> Path:
    if not database_path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {database_path}")
    if backup_path is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = database_path.with_name(
            f"{database_path.name}.phase2j-{timestamp}.bak"
        )
    if backup_path.exists():
        raise FileExistsError(f"Refusing to overwrite database backup: {backup_path}")

    with closing(sqlite3.connect(str(database_path), timeout=30)) as source:
        with closing(sqlite3.connect(str(backup_path), timeout=30)) as destination:
            source.backup(destination)
    return backup_path


def _table_rows(connection: sqlite3.Connection, table: str) -> tuple[tuple, ...]:
    columns = tuple(
        row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')
    )
    selected_columns = ", ".join(f'"{column}"' for column in columns)
    return tuple(
        tuple(row)
        for row in connection.execute(
            f'SELECT {selected_columns} FROM "{table}" ORDER BY rowid'
        )
    )


def migrate(
    database_path: Path = DATABASE_PATH,
    backup_path: Optional[Path] = None,
) -> tuple[Path, tuple[str, ...], bool]:
    """Back up and transactionally add missing issue fields and the vote table."""
    database_path = Path(database_path)
    backup_path = _create_backup(database_path, backup_path)

    with closing(sqlite3.connect(str(database_path), timeout=30)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")

        try:
            table_names = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            )
            if not {"issues", "users", "audit_logs", "photos"}.issubset(table_names):
                raise RuntimeError("The existing UrbanFix tables are incomplete.")

            old_rows = {table: _table_rows(connection, table) for table in table_names}
            ticket_before = connection.execute(
                "SELECT * FROM issues WHERE ticket_id = ?",
                (TARGET_TICKET_ID,),
            ).fetchone()
            if ticket_before is None:
                raise RuntimeError(f"Required ticket {TARGET_TICKET_ID} was not found.")
            old_issue_columns = tuple(ticket_before.keys())
            original_ticket = tuple(ticket_before[column] for column in old_issue_columns)

            existing_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(issues)")
            }
            added_columns = []
            for name, definition in NEW_COLUMNS.items():
                if name in existing_columns:
                    continue
                connection.execute(f"ALTER TABLE issues ADD COLUMN {name} {definition}")
                added_columns.append(name)

            vote_table_added = "issue_votes" not in table_names
            connection.execute(VOTE_TABLE_SQL)
            vote_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(issue_votes)")
            }
            if not {"issue_id", "user_id", "created_at"}.issubset(vote_columns):
                raise RuntimeError("The issue_votes table has an unexpected schema.")

            for table, rows_before in old_rows.items():
                if table == "issues":
                    columns = tuple(
                        row["name"] for row in connection.execute("PRAGMA table_info(issues)")
                    )
                    selected = ", ".join(f'"{column}"' for column in old_issue_columns)
                    rows_after = tuple(
                        tuple(row)
                        for row in connection.execute(
                            f'SELECT {selected} FROM issues ORDER BY rowid'
                        )
                    )
                else:
                    rows_after = _table_rows(connection, table)
                if rows_after != rows_before:
                    raise RuntimeError(f"Pre-existing rows changed in table '{table}'.")

            ticket_after = connection.execute(
                f"SELECT {', '.join(f'\"{column}\"' for column in old_issue_columns)} "
                "FROM issues WHERE ticket_id = ?",
                (TARGET_TICKET_ID,),
            ).fetchone()
            if ticket_after is None or tuple(ticket_after) != original_ticket:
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

    return backup_path, tuple(added_columns), vote_table_added


if __name__ == "__main__":
    backup, columns, vote_table_added = migrate()
    print(f"Database backup: {backup}")
    print(f"Columns added: {', '.join(columns) if columns else 'none (already migrated)'}")
    print(f"Vote table added: {vote_table_added}")
    print(f"Preserved ticket: {TARGET_TICKET_ID}")
