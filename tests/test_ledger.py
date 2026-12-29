"""Ledger tests. Database tests use a temporary recon_test_* schema only."""

import psycopg
import pytest

import config
import ledger
import load_ledger
from ledger import ZERO_ADDRESS, post, read_stripe, read_usdc, transaction
from load_ledger import covers_range
from matcher import reconcile
from normalize import from_etherscan
from stripe_ingest import parse_balance

BLOCK = 500


def row(tx="0xt1", sender="0xa", receiver="0xb", value=5, block=BLOCK):
    return {
        "hash": tx,
        "from": sender,
        "to": receiver,
        "value": str(value),
        "blockNumber": str(block),
    }


# No database


def test_identical_transfers_get_stable_distinct_ids():
    postings = ledger.usdc_postings([row(), row(), row(value=6)])
    assert [p["id"][-3:] for p in postings] == ["5:1", "5:2", "6:1"]
    assert postings == ledger.usdc_postings([row(), row(), row(value=6)])


def test_stripe_postings_include_fees_only_when_charged():
    records = [
        {"currency": "USD", "group": ("ch_1",), "amount": 1000},
        {"currency": "USD", "group": ("re_1",), "amount": -400},
    ]
    transactions = [
        {"id": "txn_1", "source": "ch_1", "fee": 59},
        {"id": "txn_2", "source": "re_1", "fee": 0},
        {"id": "txn_3", "source": "po_1", "fee": 7},
    ]
    postings = ledger.stripe_postings(records, transactions)
    assert [(p["kind"], p["amount"]) for p in postings] == [
        ("charge", 1000),
        ("refund", -400),
        ("fee", -59),
    ]


def test_block_coverage():
    chunks = [{"start": 1, "end": 2}, {"start": 3, "end": 3}]
    assert covers_range(chunks, 1, 3)
    assert not covers_range(chunks, 1, 4)
    assert not covers_range(chunks[:1] * 2, 1, 2)


def test_balance_adds_available_and_pending_per_currency():
    text = (
        '{"object":"balance","livemode":false,'
        '"available":[{"amount":5,"currency":"usd"}],'
        '"pending":[{"amount":-2,"currency":"usd"},{"amount":9,"currency":"eur"}]}'
    )
    assert parse_balance(text) == {"USD": 3, "EUR": 9}
    with pytest.raises(RuntimeError):
        parse_balance(text.replace("false", "true"))


def test_database_details_are_redacted(monkeypatch):
    url = "postgresql://bob:pa55word@ep-cool-1-pooler.example.tech/db?sslmode=require"
    monkeypatch.setenv("DATABASE_URL", url)
    message = config.redact(
        f"{url} | pa55word | ep-cool-1-pooler.example.tech | endpoint ep-cool-1"
    )
    assert "pa55word" not in message
    assert "ep-cool-1" not in message


# Database


def insert(conn, entries, tx="t1"):
    """Write straight to the tables, without any of the Python checks."""
    conn.execute(
        "INSERT INTO transactions VALUES (%s, 'usdc', 'transfer', '0x', 1)", (tx,)
    )
    for line, (currency, amount) in enumerate(entries, start=1):
        conn.execute(
            "INSERT INTO entries VALUES (%s, %s, 'acct', %s, %s)",
            (tx, line, currency, amount),
        )


def count(conn, schema):
    with transaction(conn, schema):
        return tuple(
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("transactions", "entries")
        )


def test_tests_cannot_see_the_real_schema(conn, schema):
    with transaction(conn, schema):
        path = conn.execute("SELECT current_schemas(false)").fetchone()[0]
    assert path == [schema]
    assert schema != ledger.SCHEMA


@pytest.mark.parametrize(
    "entries",
    [
        [("USDC", 5), ("USDC", -4)],
        [("USDC", 5), ("USD", -5)],
        [("USDC", 0)],
        [],
    ],
    ids=["does-not-sum-to-zero", "mixed-currencies", "one-entry", "no-entries"],
)
def test_postgres_rejects_unbalanced_transactions(conn, schema, entries):
    with pytest.raises(psycopg.errors.CheckViolation):
        with transaction(conn, schema):
            insert(conn, entries)
    assert count(conn, schema) == (0, 0)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE entries SET amount = 6 WHERE line = 1",
        "UPDATE entries SET currency = 'USD' WHERE line = 1",
        "DELETE FROM entries WHERE line = 1",
        "DELETE FROM entries",
    ],
)
def test_postgres_rejects_changes_that_break_the_balance(conn, schema, statement):
    with transaction(conn, schema):
        insert(conn, [("USDC", 5), ("USDC", -5)])
    with pytest.raises(psycopg.errors.CheckViolation):
        with transaction(conn, schema):
            conn.execute(statement)
    assert count(conn, schema) == (1, 2)


def test_special_transfers_round_trip_exactly(conn, schema):
    rows = [
        row("0xsame"),
        row("0xsame"),
        row("0xself", "0xa", "0xa"),
        row("0xzero", value=0),
        row("0xmint", ZERO_ADDRESS, "0xb"),
        row("0xburn", "0xa", ZERO_ADDRESS),
        row("0xhuge", value=2**256 - 1),
    ]
    assert post(conn, schema, ledger.usdc_postings(rows)) == 7
    records, per_block = read_usdc(conn, schema, BLOCK, BLOCK)
    assert reconcile(records, from_etherscan(rows)) == {"matched": 7, "breaks": []}
    assert per_block == {BLOCK: 7}
    assert ledger.count_kinds(conn, schema) == {
        ("usdc", "transfer"): 5,
        ("usdc", "mint"): 1,
        ("usdc", "burn"): 1,
    }


def test_posting_twice_changes_nothing(conn, schema):
    postings = ledger.usdc_postings([row(), row(), row("0xt2")])
    assert post(conn, schema, postings) == 3
    assert post(conn, schema, postings) == 0
    assert count(conn, schema) == (3, 6)


def test_failure_partway_leaves_no_partial_transaction(conn, schema, monkeypatch):
    postings = ledger.usdc_postings([row(f"0xt{i}") for i in range(6)])
    real, calls = ledger.insert_entries, []

    def fails_in_the_second_batch(connection, batch):
        calls.append(1)
        if len(calls) == 2:
            real(connection, batch[:1])
            raise ConnectionError("lost connection")
        real(connection, batch)

    monkeypatch.setattr(ledger, "insert_entries", fails_in_the_second_batch)
    with pytest.raises(ConnectionError):
        post(conn, schema, postings, batch_size=2)
    assert count(conn, schema) == (2, 4)

    monkeypatch.setattr(ledger, "insert_entries", real)
    assert post(conn, schema, postings, batch_size=2) == 4
    assert count(conn, schema) == (6, 12)


def test_stripe_reads_charges_and_refunds_but_not_fees(conn, schema):
    records = [
        {"currency": "USD", "group": ("ch_1",), "amount": 1000},
        {"currency": "USD", "group": ("re_1",), "amount": -400},
    ]
    fee = [{"id": "txn_1", "source": "ch_1", "fee": 59}]
    post(conn, schema, ledger.stripe_postings(records, fee))
    assert reconcile(read_stripe(conn, schema), records)["matched"] == 2
    assert ledger.account_balance(conn, schema, "stripe_balance", "USD") == 541


def test_same_id_twice_or_a_float_is_refused(conn, schema):
    posting = ledger.usdc_postings([row()])[0]
    with pytest.raises(RuntimeError, match="same ID"):
        post(conn, schema, [posting, posting])
    with pytest.raises(TypeError):
        post(conn, schema, [posting | {"amount": 5.0}])
    assert count(conn, schema) == (0, 0)


@pytest.mark.parametrize(
    "dropped_log, covered, message",
    [
        (False, True, None),
        (True, True, "found 1 breaks"),
        (False, False, "completeness check failed"),
        (True, False, "completeness check failed"),
    ],
)
def test_run_fails_on_breaks_or_incomplete_data(
    conn, schema, monkeypatch, capsys, dropped_log, covered, message
):
    def word(value):
        return "0x" + f"{value:064x}"

    logs = [
        {"transactionHash": tx, "topics": ["", word(10), word(11)], "data": word(5)}
        for tx in ("0xt1", "0xt2")
    ]
    sender, receiver = "0x" + f"{10:040x}", "0x" + f"{11:040x}"
    rows = [row(tx, sender, receiver) for tx in ("0xt1", "0xt2")]
    files = (BLOCK, BLOCK, rows, logs[dropped_log:], {"etherscan": covered})
    empty = {name: [] for name in ("charges", "refunds", "balance_transactions")}
    monkeypatch.setattr(load_ledger, "load_usdc_files", lambda *args: files)
    monkeypatch.setattr(load_ledger, "load_stripe_files", lambda *args: (0, empty))
    monkeypatch.setattr(
        load_ledger.stripe_ingest, "fetch_balance", lambda cutoff: ({}, False)
    )
    if message is None:
        load_ledger.run(conn, schema)
    else:
        with pytest.raises(RuntimeError, match=message):
            load_ledger.run(conn, schema)
    # The breaks are printed even when a completeness check fails.
    assert f"USDC: matched {2 - dropped_log}, breaks {int(dropped_log)}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "balance, status",
    [(41, "PASS"), (941, "FAIL"), (40, "FAIL")],
    ids=["payout-explains-it", "payout-ignored", "one-cent-off"],
)
def test_balance_check_accounts_for_excluded_payouts(
    conn, schema, monkeypatch, capsys, balance, status
):
    charge = {
        "id": "ch_1",
        "amount": 1000,
        "amount_captured": 1000,
        "currency": "usd",
        "status": "succeeded",
        "captured": True,
        "created": 1,
        "balance_transaction": "txn_1",
        "payment_method_details": {"type": "card"},
    }
    paid = {"id": "txn_1", "source": "ch_1", "type": "charge", "currency": "usd"}
    payout = {"id": "txn_2", "source": "po_1", "type": "payout", "currency": "usd"}
    data = {
        "charges": [charge],
        "refunds": [],
        "balance_transactions": [
            paid | {"amount": 1000, "fee": 59, "net": 941},
            payout | {"amount": -900, "fee": 0, "net": -900},
        ],
    }
    files = (BLOCK, BLOCK, [], [], {})
    monkeypatch.setattr(load_ledger, "load_usdc_files", lambda *args: files)
    monkeypatch.setattr(load_ledger, "load_stripe_files", lambda *args: (2, data))
    monkeypatch.setattr(
        load_ledger.stripe_ingest, "fetch_balance", lambda cutoff: ({"USD": balance}, False)
    )
    outcome = load_ledger.evaluate(conn, schema)
    [(actual, label)] = [c for c in outcome["checks"] if "Balance API" in c[1]]
    assert actual == status, label
    assert "-900" in label
    assert outcome["breaks"] == []
