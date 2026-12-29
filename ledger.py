"""Post to and read from the Postgres ledger.

A posting is one ledger transaction with two entries: "amount" on "account",
and the exact opposite on "contra_account".
"""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql

from config import get_secret, redact
from normalize import stripe_record, usdc_record

SCHEMA = "recon"
BATCH_SIZE = 1000
ZERO_ADDRESS = "0x" + "0" * 40


# Build postings. Pure functions.


def usdc_postings(rows):
    """One posting per Etherscan row.

    Identical transfers get an occurrence number, so each keeps its own ID and
    loading the same rows again produces the same IDs.
    """
    seen, postings = Counter(), []
    for row in rows:
        amount = int(row["value"])
        tx_hash, sender, receiver = usdc_record(
            row["hash"], row["from"], row["to"], amount
        )["group"]
        key = f"usdc:{tx_hash}:{sender}:{receiver}:{amount}"
        seen[key] += 1
        kind = "transfer"
        if sender == ZERO_ADDRESS:
            kind = "mint"
        elif receiver == ZERO_ADDRESS:
            kind = "burn"
        postings.append(
            {
                "id": f"{key}:{seen[key]}",
                "source": "usdc",
                "kind": kind,
                "external_id": tx_hash,
                "block_number": int(row["blockNumber"]),
                "currency": "USDC",
                "amount": amount,
                "account": receiver,
                "contra_account": sender,
            }
        )
    return postings


def stripe_postings(ledger_records, transactions):
    """One posting per charge and refund, plus one per non-zero fee.

    Fees exist only on balance transactions, which are also the check, so they
    are posted but never independently verified.
    """

    def posting(kind, external_id, amount, contra_account):
        return {
            "id": f"stripe:{kind}:{external_id}",
            "source": "stripe",
            "kind": kind,
            "external_id": external_id,
            "block_number": None,
            "currency": "USD",
            "amount": amount,
            "account": "stripe_balance",
            "contra_account": contra_account,
        }

    postings, posted = [], set()
    for record in ledger_records:
        (object_id,), amount = record["group"], record["amount"]
        kind = "refund" if amount < 0 else "charge"
        postings.append(posting(kind, object_id, amount, "customer_payments"))
        posted.add(object_id)
    for transaction in transactions:
        if transaction["source"] in posted and transaction["fee"]:
            postings.append(
                posting("fee", transaction["id"], -transaction["fee"], "stripe_fees")
            )
    return postings


# Database


def connect():
    """Open a connection that commits only through transaction()."""
    try:
        # The connection goes through a pooler, which does not keep prepared
        # statements between transactions.
        return psycopg.connect(
            get_secret("DATABASE_URL"),
            autocommit=True,
            prepare_threshold=None,
            connect_timeout=20,
        )
    except psycopg.Error as error:
        # The message can contain the host and its IP address, so leave it out.
        raise RuntimeError(f"Could not connect: {type(error).__name__}") from None


@contextmanager
def transaction(conn, schema):
    """Run a block atomically in one schema. Everything rolls back on error."""
    with conn.transaction():
        # Local to this transaction, because the pooler may switch sessions.
        conn.execute("SELECT set_config('search_path', %s, true)", (schema,))
        yield


def create_schema(conn, schema):
    """Create the tables if they do not exist. Never changes existing ones."""
    with transaction(conn, schema):
        conn.execute(
            sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema))
        )
        if conn.execute("SELECT to_regclass('transactions')").fetchone()[0] is None:
            conn.execute(Path(__file__).with_name("schema.sql").read_text())


def insert_transactions(conn, batch):
    columns = ("id", "source", "kind", "external_id", "block_number")
    return conn.execute(
        """
        INSERT INTO transactions (id, source, kind, external_id, block_number)
        SELECT * FROM unnest(
            %s::text[], %s::text[], %s::text[], %s::text[], %s::bigint[]
        )
        ON CONFLICT (id) DO NOTHING
        """,
        [[p[column] for p in batch] for column in columns],
    ).rowcount


def insert_entries(conn, batch):
    lines = [(p["id"], 1, p["account"], p["currency"], p["amount"]) for p in batch]
    lines += [
        (p["id"], 2, p["contra_account"], p["currency"], -p["amount"]) for p in batch
    ]
    conn.execute(
        """
        INSERT INTO entries (transaction_id, line, account, currency, amount)
        SELECT * FROM unnest(
            %s::text[], %s::smallint[], %s::text[], %s::text[], %s::numeric[]
        )
        ON CONFLICT (transaction_id, line) DO NOTHING
        """,
        [list(column) for column in zip(*lines)],
    )


def post(conn, schema, postings, batch_size=BATCH_SIZE):
    """Post in batches, each fully saved or not at all. Return how many were new."""
    if len({p["id"] for p in postings}) != len(postings):
        raise RuntimeError("Two postings have the same ID")
    if any(type(p["amount"]) is not int for p in postings):
        raise TypeError("Posting amounts must be integers")
    new = 0
    for start in range(0, len(postings), batch_size):
        batch = postings[start : start + batch_size]
        with transaction(conn, schema):
            added = insert_transactions(conn, batch)
            insert_entries(conn, batch)
        new += added
    return new


READ_SQL = """
    SELECT t.external_id, t.block_number, one.account, two.account,
           one.currency, one.amount
    FROM transactions t
    JOIN entries one ON one.transaction_id = t.id AND one.line = 1
    JOIN entries two ON two.transaction_id = t.id AND two.line = 2
"""


def read_usdc(conn, schema, start, end):
    """Return (normalized records, Counter of transfers per block)."""
    with transaction(conn, schema):
        rows = conn.execute(
            READ_SQL + "WHERE t.source = 'usdc' AND t.block_number BETWEEN %s AND %s",
            (start, end),
        ).fetchall()
    records = [
        usdc_record(tx_hash, sender, receiver, int(amount)) | {"currency": currency}
        for tx_hash, _, receiver, sender, currency, amount in rows
    ]
    return records, Counter(row[1] for row in rows)


def read_stripe(conn, schema):
    """Return normalized charges and refunds. Fees have nothing to match."""
    with transaction(conn, schema):
        rows = conn.execute(
            READ_SQL + "WHERE t.source = 'stripe' AND t.kind IN ('charge', 'refund')"
        ).fetchall()
    return [
        stripe_record(object_id, int(amount), currency)
        for object_id, _, _, _, currency, amount in rows
    ]


def account_balance(conn, schema, account, currency):
    with transaction(conn, schema):
        total = conn.execute(
            "SELECT coalesce(sum(amount), 0) FROM entries"
            " WHERE account = %s AND currency = %s",
            (account, currency),
        ).fetchone()[0]
    return int(total)


def count_kinds(conn, schema):
    """Return {(source, kind): number of ledger transactions}."""
    with transaction(conn, schema):
        rows = conn.execute(
            "SELECT source, kind, count(*) FROM transactions GROUP BY 1, 2"
        ).fetchall()
    return {(source, kind): count for source, kind, count in rows}


def safe_message(error):
    """Return a database error's main message without connection details."""
    detail = getattr(getattr(error, "diag", None), "message_primary", None)
    return redact(f"{type(error).__name__}: {detail or error}")
