-- Drafts for the upcoming invoicing feature. Not read or written by any
-- service yet.
CREATE TABLE billing_drafts (
    id         bigserial PRIMARY KEY,
    account_id bigint NOT NULL REFERENCES accounts (id),
    body       jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
