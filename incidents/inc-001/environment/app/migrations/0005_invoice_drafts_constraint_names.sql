-- The rename in 0004 left the foreign key with its old name. Recreate it so
-- constraint names match the table.
ALTER TABLE invoice_drafts DROP CONSTRAINT billing_drafts_account_id_fkey;
ALTER TABLE invoice_drafts
    ADD CONSTRAINT invoice_drafts_account_id_fkey
    FOREIGN KEY (account_id) REFERENCES accounts (id);
