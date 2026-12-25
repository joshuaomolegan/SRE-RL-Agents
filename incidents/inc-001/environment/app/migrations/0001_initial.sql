CREATE TABLE accounts (
    id            bigint PRIMARY KEY,
    email         text NOT NULL UNIQUE,
    plan          text NOT NULL,
    balance_cents bigint NOT NULL DEFAULT 0,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE payments (
    id              bigserial PRIMARY KEY,
    account_id      bigint NOT NULL REFERENCES accounts (id),
    amount_cents    bigint NOT NULL CHECK (amount_cents > 0),
    idempotency_key text NOT NULL UNIQUE,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX payments_account_created_idx ON payments (account_id, created_at);

GRANT SELECT, UPDATE ON accounts TO billing_app;
GRANT SELECT, INSERT ON payments TO billing_app;
GRANT USAGE ON SEQUENCE payments_id_seq TO billing_app;
GRANT SELECT ON accounts, payments TO billing_statements;
