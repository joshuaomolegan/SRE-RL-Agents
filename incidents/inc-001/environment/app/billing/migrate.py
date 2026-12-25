"""Apply pending SQL migrations from /app/migrations in filename order.

Each migration runs in its own transaction and is recorded in
schema_migrations. Exit status is non-zero on failure so the deploy pipeline
(a Kubernetes Job) can retry.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time

import psycopg

DSN = os.environ["DATABASE_URL"]
MIGRATIONS = pathlib.Path(os.environ.get("MIGRATIONS_DIR", "/app/migrations"))


def emit(**fields: object) -> None:
    print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields}), flush=True)


def main() -> int:
    files = sorted(MIGRATIONS.glob("*.sql"))
    with psycopg.connect(DSN, application_name="migrate") as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.commit()
        applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        conn.commit()
        pending = [f for f in files if f.stem not in applied]
        emit(level="info", msg="migrations pending", count=len(pending),
             versions=[f.stem for f in pending])
        for f in pending:
            started = time.monotonic()
            emit(level="info", msg="applying migration", version=f.stem)
            try:
                conn.execute(f.read_text())
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f.stem,))
                conn.commit()
            except psycopg.Error as exc:
                conn.rollback()
                emit(level="error", msg="migration failed", version=f.stem,
                     error=str(exc).strip(), seconds=round(time.monotonic() - started, 1))
                return 1
            emit(level="info", msg="migration applied", version=f.stem,
                 seconds=round(time.monotonic() - started, 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
