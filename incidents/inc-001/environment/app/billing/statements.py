"""Monthly statements run.

Builds one statement per account for a billing period. The whole run is a
single REPEATABLE READ transaction so every statement comes from the same
snapshot of accounts and payments; nothing is visible to customers until the
run commits. Work is throttled between chunks to keep load off the shared
primary during business hours.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid

import psycopg

DSN = os.environ["DATABASE_URL"]
PERIOD = os.environ["STATEMENT_PERIOD"]  # e.g. 2026-11
CHUNK = int(os.environ.get("STATEMENT_CHUNK_SIZE", "250"))
PAUSE = float(os.environ.get("STATEMENT_CHUNK_PAUSE_SECONDS", "20"))


def emit(**fields: object) -> None:
    print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields}), flush=True)


def main() -> int:
    run_id = os.environ.get("STATEMENT_RUN_ID") or str(uuid.uuid4())
    with psycopg.connect(DSN, autocommit=True, application_name="statements") as ctl:
        ctl.execute(
            "INSERT INTO statement_runs (run_id, period, status) VALUES (%s, %s, 'running')",
            (run_id, PERIOD),
        )
    emit(level="info", msg="statement run started", run_id=run_id, period=PERIOD)

    with psycopg.connect(DSN, application_name="statements") as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        (lo, hi) = conn.execute("SELECT min(id), max(id) FROM accounts").fetchone()
        total = hi - lo + 1
        done = 0
        start = lo
        while start <= hi:
            end = start + CHUNK - 1
            conn.execute(
                """
                INSERT INTO statements (run_id, account_id, period, total_cents, payment_count)
                SELECT %(run)s, a.id, %(period)s,
                       coalesce(sum(p.amount_cents), 0), count(p.id)
                FROM accounts a
                LEFT JOIN payments p
                  ON p.account_id = a.id
                 AND p.created_at >= to_date(%(period)s, 'YYYY-MM')
                 AND p.created_at < to_date(%(period)s, 'YYYY-MM') + interval '1 month'
                WHERE a.id BETWEEN %(lo)s AND %(hi)s
                GROUP BY a.id
                """,
                {"run": run_id, "period": PERIOD, "lo": start, "hi": end},
            )
            done += min(end, hi) - start + 1
            start = end + 1
            emit(level="info", msg="chunk done", run_id=run_id, progress=f"{done}/{total}")
            if start <= hi:
                time.sleep(PAUSE)
        conn.execute(
            # clock_timestamp(), not now(): now() is the transaction's start time.
            "UPDATE statement_runs SET status = 'complete', finished_at = clock_timestamp()"
            " WHERE run_id = %s",
            (run_id,),
        )
        conn.commit()
    emit(level="info", msg="statement run complete", run_id=run_id, accounts=total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
