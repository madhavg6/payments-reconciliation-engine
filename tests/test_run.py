"""Tests for run.py. No API calls, and only temporary database schemas."""

import pytest

import run
import seed_stripe
import stripe_ingest
from ledger import transaction
from load_ledger import find_problem


def seeded_data():
    def item(seed_id, amount):
        return {"metadata": {seed_stripe.SEED_KEY: seed_id}, "amount": amount}

    return {
        "charges": [
            item(seed_stripe.charge_id(n), amount)
            for n, amount in enumerate(seed_stripe.CHARGES, start=1)
        ],
        "refunds": [
            item(seed_stripe.refund_id(n), amount)
            for n, (_, amount) in enumerate(seed_stripe.REFUNDS, start=1)
        ],
    }


BREAK = {
    "type": "amount_mismatch",
    "ambiguous": True,
    "currency": "USDC",
    "group": ("0xt", "0xa", "0xb"),
    "ledger_amount": 2**256 - 1,
    "source_amount": 5,
}


def outcome(status="PASS", breaks=()):
    return {
        "start_block": 1,
        "end_block": 2,
        "stripe_cutoff": 3,
        "stripe": seeded_data(),
        "records": 10,
        "posted": (4, 0),
        "not_posted": {},
        "checks": [(status, "a check")],
        "results": {"USDC": {"matched": 4, "breaks": list(breaks)}},
        "matched": 4,
        "breaks": list(breaks),
    }


# Judging


def test_only_a_full_pass_has_no_problem():
    assert find_problem(outcome()) is None
    assert "failed" in find_problem(outcome("FAIL"))
    assert "could not run" in find_problem(outcome("SKIP"))
    assert "1 breaks" in find_problem(outcome(breaks=[BREAK]))


def test_all_seeds_present():
    data = seeded_data()
    data["charges"].append({"metadata": {}, "amount": 1})
    assert run.check_seeds(data)[0] == "PASS"


@pytest.mark.parametrize("name", ["charges", "refunds"])
def test_missing_or_changed_seed_fails(name):
    data = seeded_data()
    lost = data[name].pop()
    assert run.check_seeds(data)[0] == "FAIL"
    data[name].append(lost | {"amount": lost["amount"] + 1})
    assert run.check_seeds(data)[0] == "FAIL"


# Folders and the cutoff


def test_default_uses_the_newest_complete_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "RUNS", tmp_path)
    monkeypatch.setattr(run, "DATA", tmp_path / "data")
    with pytest.raises(SystemExit, match="--fresh"):
        run.newest_complete_folder()
    (tmp_path / "data" / "blocks_100").mkdir(parents=True)
    assert run.newest_complete_folder() == run.DATA
    for name, complete in (("20260101", True), ("20260102", True), ("20260103", False)):
        (tmp_path / name).mkdir()
        if complete:
            (tmp_path / name / run.MARKER).touch()
    assert run.newest_complete_folder().name == "20260102"


def test_resume_needs_an_existing_run_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "RUNS", tmp_path / "runs")
    (tmp_path / "runs" / "one").mkdir(parents=True)
    assert run.resume_folder("one").name == "one"
    for name in ("two", "..", "../runs/one"):
        with pytest.raises(SystemExit):
            run.resume_folder(name)


@pytest.mark.parametrize("now, expected", [(1000, 60), (1045, 15), (1060, 0), (5000, 0)])
def test_waits_out_the_rest_of_the_cutoff_margin(now, expected):
    waits = []
    stripe_ingest.wait_out_cutoff(1000, now=lambda: now, sleep=waits.append)
    assert waits == [expected]


def test_ingest_reads_stripe_last_and_marks_the_folder_complete(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(run.ingest_usdc, "load_or_create_range", lambda *a: (1, 2))
    monkeypatch.setattr(run.ingest_usdc, "ingest_etherscan", lambda *a: calls.append("etherscan"))
    monkeypatch.setattr(run.ingest_usdc, "ingest_alchemy", lambda *a: calls.append("alchemy"))
    monkeypatch.setattr(run.stripe_ingest, "wait_out_cutoff", lambda c: calls.append("wait"))

    def stripe_fails(*args):
        calls.append("stripe")
        raise RuntimeError("stripe is down")

    monkeypatch.setattr(run.stripe_ingest, "ingest_all", stripe_fails)
    with pytest.raises(RuntimeError):
        run.ingest(tmp_path, {})
    assert calls == ["etherscan", "alchemy", "wait", "stripe"]
    assert not (tmp_path / run.MARKER).exists()

    monkeypatch.setattr(run.stripe_ingest, "ingest_all", lambda *a: {})
    run.ingest(tmp_path, {})
    assert (tmp_path / run.MARKER).exists()


# Run history


def read(conn, schema, query):
    with transaction(conn, schema):
        return conn.execute(query).fetchall()


def test_pass_is_recorded(conn, schema, monkeypatch, tmp_path):
    monkeypatch.setattr(run, "evaluate", lambda *args: outcome())
    assert run.run_pipeline(schema, "saved", tmp_path) is True
    assert read(
        conn, schema, "SELECT status, error, records, matched, breaks, start_block FROM runs"
    ) == [("passed", None, 10, 4, 0, 1)]


def test_breaks_are_saved_and_fail_the_run(conn, schema, monkeypatch, tmp_path):
    monkeypatch.setattr(run, "evaluate", lambda *args: outcome(breaks=[BREAK, BREAK]))
    assert run.run_pipeline(schema, "saved", tmp_path) is False
    assert read(conn, schema, "SELECT status, breaks FROM runs") == [("failed", 2)]
    rows = read(
        conn,
        schema,
        "SELECT type, ambiguous, match_group, ledger_amount, source_amount FROM run_breaks",
    )
    assert rows == [("amount_mismatch", True, ["0xt", "0xa", "0xb"], 2**256 - 1, 5)] * 2


@pytest.mark.parametrize(
    "error", [RuntimeError("it broke"), SystemExit("no key"), KeyboardInterrupt()]
)
def test_crash_is_recorded_as_failed(conn, schema, monkeypatch, tmp_path, error):
    def crashes(*args):
        raise error

    monkeypatch.setattr(run, "evaluate", crashes)
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            run.run_pipeline(schema, "saved", tmp_path)
    else:
        assert run.run_pipeline(schema, "saved", tmp_path) is False
    [(status, message, breaks)] = read(conn, schema, "SELECT status, error, breaks FROM runs")
    assert (status, breaks) == ("failed", None)
    assert type(error).__name__ in message


def test_abandoned_run_is_closed_by_the_next_one(conn, schema, tmp_path):
    old = run.start_run(schema, "saved", tmp_path)
    with transaction(conn, schema):
        conn.execute("UPDATE runs SET started_at = now() - interval '2 hours'")
    new = run.start_run(schema, "saved", tmp_path)
    assert read(conn, schema, "SELECT id, status FROM runs ORDER BY id") == [
        (old, "failed"),
        (new, "running"),
    ]
