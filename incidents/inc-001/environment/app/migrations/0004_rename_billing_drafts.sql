-- Product naming settled on "invoice drafts".
ALTER TABLE billing_drafts RENAME TO invoice_drafts;
ALTER SEQUENCE billing_drafts_id_seq RENAME TO invoice_drafts_id_seq;
ALTER INDEX billing_drafts_pkey RENAME TO invoice_drafts_pkey;
