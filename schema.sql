-- Double-entry ledger. Names have no schema, so the same file builds the real
-- schema and the test schema, depending on search_path.

CREATE TABLE transactions (
    id           text PRIMARY KEY,
    source       text NOT NULL CHECK (source IN ('usdc', 'stripe')),
    kind         text NOT NULL CHECK (
        kind IN ('transfer', 'mint', 'burn', 'charge', 'refund', 'fee')
    ),
    external_id  text NOT NULL,  -- transaction hash or Stripe ID
    block_number bigint,         -- USDC only
    posted_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((source = 'usdc') = (block_number IS NOT NULL))
);

CREATE INDEX transactions_block ON transactions (block_number);

-- Line 1 is the receiving wallet or the Stripe balance. Line 2 is the other side.
CREATE TABLE entries (
    transaction_id text NOT NULL REFERENCES transactions (id),
    line           smallint NOT NULL CHECK (line IN (1, 2)),
    account        text NOT NULL,
    currency       text NOT NULL CHECK (currency IN ('USD', 'USDC')),
    amount         numeric(78, 0) NOT NULL,  -- smallest unit
    PRIMARY KEY (transaction_id, line)
);

CREATE INDEX entries_account ON entries (account);

-- SET search_path FROM CURRENT ties each function to the schema it is created in.
CREATE FUNCTION check_transaction(tx text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM transactions WHERE id = tx) THEN
        RETURN;  -- The whole transaction was deleted.
    END IF;
    IF (SELECT count(*) FROM entries WHERE transaction_id = tx) <> 2 THEN
        RAISE EXCEPTION 'ledger transaction % does not have two entries', tx
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (
        SELECT 1 FROM entries WHERE transaction_id = tx
        GROUP BY currency HAVING sum(amount) <> 0
    ) THEN
        RAISE EXCEPTION 'ledger transaction % does not sum to zero', tx
            USING ERRCODE = 'check_violation';
    END IF;
END $$;

CREATE FUNCTION on_transaction_change() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    PERFORM check_transaction(NEW.id);
    RETURN NULL;
END $$;

CREATE FUNCTION on_entry_change() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF TG_OP <> 'DELETE' THEN
        PERFORM check_transaction(NEW.transaction_id);
    END IF;
    IF TG_OP <> 'INSERT' THEN
        PERFORM check_transaction(OLD.transaction_id);
    END IF;
    RETURN NULL;
END $$;

-- Deferred: the check runs at commit, once both entries are in place.
CREATE CONSTRAINT TRIGGER transaction_is_balanced
    AFTER INSERT OR UPDATE ON transactions
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION on_transaction_change();

CREATE CONSTRAINT TRIGGER entry_is_balanced
    AFTER INSERT OR UPDATE OR DELETE ON entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION on_entry_change();
