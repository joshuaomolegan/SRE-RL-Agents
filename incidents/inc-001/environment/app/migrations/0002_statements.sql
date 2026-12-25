CREATE TABLE statement_runs (
    run_id      text PRIMARY KEY,
    period      text NOT NULL,
    status      text NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

CREATE TABLE statements (
    run_id        text NOT NULL REFERENCES statement_runs (run_id),
    account_id    bigint NOT NULL REFERENCES accounts (id),
    period        text NOT NULL,
    total_cents   bigint NOT NULL,
    payment_count integer NOT NULL,
    PRIMARY KEY (run_id, account_id)
);

GRANT SELECT, INSERT, UPDATE ON statement_runs, statements TO billing_statements;
GRANT SELECT ON statement_runs, statements TO billing_app;
