"""Stripe ingest and normalizing tests. Fake responses only, no network."""

import json
from types import SimpleNamespace

import pytest

from matcher import reconcile
from normalize import AWAITING_SECONDS, from_stripe
from stripe_ingest import balance_totals, ingest_list, parse_page

CUTOFF = 1_000_000


def charge(number=1, amount=1000, **changes):
    return {
        "id": f"ch_{number}",
        "amount": amount,
        "amount_captured": amount,
        "currency": "usd",
        "status": "succeeded",
        "captured": True,
        "created": CUTOFF - 10,
        "balance_transaction": f"txn_ch_{number}",
        "payment_method_details": {"type": "card"},
    } | changes


def refund(number=1, amount=400, **changes):
    return {
        "id": f"re_{number}",
        "charge": "ch_1",
        "amount": amount,
        "currency": "usd",
        "status": "succeeded",
        "created": CUTOFF - 5,
        "balance_transaction": f"txn_re_{number}",
    } | changes


def transaction(source, amount, fee=0, **changes):
    return {
        "id": f"txn_{source}",
        "source": source,
        "amount": amount,
        "fee": fee,
        "net": amount - fee,
        "currency": "usd",
        "status": "available",
        "type": "charge" if amount > 0 else "refund",
    } | changes


def breaks(charges, refunds, transactions):
    parts = from_stripe(charges, refunds, transactions, CUTOFF)
    return [b["type"] for b in reconcile(parts["ledger"], parts["source"])["breaks"]]


# Matching


def test_charge_with_full_and_partial_refunds_matches():
    charges = [charge(1), charge(2, 500)]
    refunds = [refund(1, 400), refund(2, 600), refund(3, 200, charge="ch_2")]
    transactions = [
        transaction("ch_1", 1000, fee=59),
        transaction("ch_2", 500, fee=45),
        transaction("re_1", -400),
        transaction("re_2", -600),
        transaction("re_3", -200),
    ]
    assert breaks(charges, refunds, transactions) == []


def test_each_break_type():
    good = [transaction("ch_1", 1000)]
    assert breaks([charge()], [], good) == []
    assert breaks([], [], good) == ["missing_in_ledger"]
    assert breaks([charge()], [], []) == ["missing_in_source"]
    assert breaks([charge(), charge()], [], good) == ["duplicate"]
    assert breaks([charge(amount=999)], [], good) == ["amount_mismatch"]


def test_refund_recorded_with_the_wrong_sign_is_caught():
    transactions = [transaction("ch_1", 1000), transaction("re_1", 400)]
    assert breaks([charge()], [refund()], transactions) == ["amount_mismatch"]


# Not available yet


def test_pending_funds_are_matched_normally():
    assert breaks([charge()], [], [transaction("ch_1", 1000, status="pending")]) == []


@pytest.mark.parametrize(
    "age, expected",
    [(0, "awaiting"), (AWAITING_SECONDS - 1, "awaiting"), (AWAITING_SECONDS, "ledger")],
)
def test_awaiting_lasts_one_hour_before_the_cutoff(age, expected):
    late = charge(balance_transaction=None, created=CUTOFF - age)
    parts = from_stripe([late], [], [], CUTOFF)
    assert len(parts[expected]) == 1
    assert sum(len(part) for part in parts.values()) == 1


def test_named_but_absent_transaction_is_a_break():
    assert breaks([charge()], [], []) == ["missing_in_source"]


def test_pending_refund_without_a_transaction_is_awaiting():
    waiting = refund(status="pending", balance_transaction=None)
    parts = from_stripe([charge()], [waiting], [transaction("ch_1", 1000)], CUTOFF)
    assert [r["group"] for r in parts["awaiting"]] == [("re_1",)]


# Excluded and unsupported


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"status": "failed"}, "charge: status failed"),
        ({"captured": False}, "charge: not captured"),
        ({"amount_captured": 600}, "charge: partial capture"),
        ({"currency": "eur"}, "charge: not USD"),
        ({"payment_method_details": {"type": "link"}}, "charge: not a card payment"),
    ],
)
def test_excluded_charge_takes_its_refund_and_transaction_with_it(changes, reason):
    parts = from_stripe(
        [charge(**changes)], [refund()], [transaction("ch_1", 1000)], CUTOFF
    )
    assert [r["reason"] for r in parts["excluded"]] == [
        reason,
        "refund: its charge is excluded",
        "balance transaction: its charge or refund is excluded",
    ]
    assert parts["ledger"] == parts["source"] == parts["awaiting"] == []


def test_failed_refund_and_payout_are_reported():
    transactions = [
        transaction("ch_1", 1000),
        transaction("re_1", -400),
        transaction("re_1", 400, id="txn_back", type="refund_failure"),
        transaction("po_1", -900, type="payout"),
    ]
    parts = from_stripe([charge()], [refund(status="failed")], transactions, CUTOFF)
    assert len(parts["ledger"]) == len(parts["source"]) == 1
    assert sorted(r["reason"] for r in parts["excluded"]) == [
        "balance transaction: its charge or refund is excluded",
        "balance transaction: type payout",
        "balance transaction: type refund_failure",
        "refund: status failed",
    ]


# Totals


def test_totals_and_gross_minus_fee():
    rows = [transaction("ch_1", 1000, fee=59), transaction("ch_2", 500, fee=45)]
    assert balance_totals(rows) == {("USD", "charge"): [2, 1500, 104, 1396]}


def test_net_that_does_not_add_up_stops():
    with pytest.raises(RuntimeError, match="gross - fee"):
        balance_totals([transaction("ch_1", 1000, fee=59, net=940)])


# Pages


class FakeList:
    """Serves items in pages, like Stripe. Can fail on one request."""

    def __init__(self, count, size, fail_on=None):
        self.items = [{"id": f"ch_{i}", "created": CUTOFF} for i in range(count)]
        self.size, self.fail_on, self.requests = size, fail_on, []

    def send(self, name, cutoff, after):
        self.requests.append(after)
        if len(self.requests) == self.fail_on:
            return SimpleNamespace(status_code=400, text="bad request", headers={})
        ids = [item["id"] for item in self.items]
        start = ids.index(after) + 1 if after else 0
        end = start + self.size
        body = {
            "object": "list",
            "data": self.items[start:end],
            "has_more": end < len(self.items),
        }
        return SimpleNamespace(status_code=200, text=json.dumps(body), headers={})


def test_all_pages_are_followed_and_a_second_run_adds_nothing(tmp_path):
    path, fake = tmp_path / "charges.jsonl", FakeList(5, size=2)
    items, new = ingest_list(path, "charges", CUTOFF, send=fake.send)
    assert (items, new) == (fake.items, 3)
    before = path.read_bytes()
    assert ingest_list(path, "charges", CUTOFF, send=fake.send) == (fake.items, 0)
    assert path.read_bytes() == before
    assert len(fake.requests) == 3


def test_interrupted_ingest_resumes_after_the_last_saved_page(tmp_path):
    path, fake = tmp_path / "charges.jsonl", FakeList(5, size=2, fail_on=2)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        ingest_list(path, "charges", CUTOFF, send=fake.send)
    assert ingest_list(path, "charges", CUTOFF, send=fake.send) == (fake.items, 2)
    assert fake.requests == [None, "ch_1", "ch_1", "ch_3"]


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "no"}},
        {"object": "list", "data": []},
        {"object": "list", "data": [], "has_more": True},
        {"object": "list", "data": [{"id": "a", "created": CUTOFF + 1}], "has_more": False},
        {
            "object": "list",
            "data": [{"id": "a", "created": 1, "livemode": True}],
            "has_more": False,
        },
    ],
)
def test_bad_pages_fail(body):
    with pytest.raises(RuntimeError):
        parse_page(json.dumps(body), "charges", CUTOFF)


def test_exchange_rates_are_not_floats():
    text = '{"object":"list","has_more":false,"data":[{"id":"a","created":1,"exchange_rate":1.10}]}'
    items, _ = parse_page(text, "balance_transactions", CUTOFF)
    assert items[0]["exchange_rate"] == "1.10"
