"""Matcher tests. Amounts are ledger first, then source."""

import json
import random
from pathlib import Path

import pytest

from matcher import reconcile
from normalize import from_alchemy, from_etherscan

DOUBLE = json.loads(
    (Path(__file__).parent / "fixtures" / "double_transfer.json").read_text()
)
ZERO_ADDRESS = "0x" + "0" * 40


def records(*amounts, group=("0xtx", "0xa", "0xb"), currency="USDC"):
    return [{"currency": currency, "group": group, "amount": a} for a in amounts]


def summary(ledger, source):
    """Return [(type, ledger_amount, source_amount, ambiguous)]."""
    return [
        (b["type"], b["ledger_amount"], b["source_amount"], b["ambiguous"])
        for b in reconcile(ledger, source)["breaks"]
    ]


# Each break type


def test_equal_records_match():
    assert reconcile(records(5), records(5)) == {"matched": 1, "breaks": []}


def test_missing_in_ledger():
    assert summary([], records(5)) == [("missing_in_ledger", None, 5, False)]


def test_missing_in_source():
    assert summary(records(5), []) == [("missing_in_source", 5, None, False)]


def test_duplicate():
    assert summary(records(5, 5), records(5)) == [("duplicate", 5, None, False)]


def test_amount_mismatch():
    assert summary(records(5), records(6)) == [("amount_mismatch", 5, 6, False)]


# Identical, self, and zero-value transfers


def test_identical_transfers_match_by_count():
    assert reconcile(records(5, 5, 5), records(5, 5, 5))["matched"] == 3


def test_missing_copy_is_missing_not_duplicate():
    assert summary(records(5), records(5, 5)) == [("missing_in_ledger", None, 5, False)]


def test_extra_copy_of_identical_transfers_is_duplicate():
    assert summary(records(5, 5, 5), records(5, 5)) == [("duplicate", 5, None, False)]


def test_deduplicating_loses_a_real_transfer_and_counting_does_not():
    ledger, source = from_etherscan(DOUBLE["etherscan"]), from_alchemy(DOUBLE["alchemy"])
    assert reconcile(ledger, source) == {"matched": 2, "breaks": []}

    unique = {(r["currency"], r["group"], r["amount"]): r for r in ledger}
    deduplicated = list(unique.values())
    assert sum(r["amount"] for r in ledger) == 2 * 112375315421
    assert sum(r["amount"] for r in deduplicated) == 112375315421
    assert summary(deduplicated, source) == [
        ("missing_in_ledger", None, 112375315421, False)
    ]


@pytest.mark.parametrize(
    "group",
    [
        ("0xtx", "0xa", "0xa"),
        ("0xtx", ZERO_ADDRESS, "0xb"),
        ("0xtx", "0xa", ZERO_ADDRESS),
    ],
    ids=["self-transfer", "mint", "burn"],
)
def test_special_addresses_follow_the_same_rules(group):
    assert summary(records(5, group=group), records(5, group=group)) == []
    assert summary([], records(5, group=group)) == [("missing_in_ledger", None, 5, False)]


def test_zero_value_transfer_is_a_real_record():
    assert reconcile(records(0), records(0))["matched"] == 1
    assert summary([], records(0)) == [("missing_in_ledger", None, 0, False)]
    assert summary(records(0, 0), records(0)) == [("duplicate", 0, None, False)]
    assert summary(records(0), records(5)) == [("amount_mismatch", 0, 5, False)]


# Several errors in one group


def test_one_ledger_row_and_two_source_rows():
    assert summary(records(10), records(20, 30)) == [
        ("amount_mismatch", 10, 20, True),
        ("missing_in_ledger", None, 30, True),
    ]


def test_two_ledger_rows_and_one_source_row():
    assert summary(records(20, 30), records(10)) == [
        ("amount_mismatch", 20, 10, True),
        ("missing_in_source", 30, None, True),
    ]


def test_wrong_amount_that_equals_another_transfer_is_ambiguous():
    # Either 200 was recorded as 100, or 100 was duplicated and 200 is missing.
    assert summary(records(100, 100), records(100, 200)) == [
        ("amount_mismatch", 100, 200, True)
    ]


def test_group_with_a_match_and_several_errors():
    result = reconcile(records(1, 7, 7, 40), records(1, 7, 50))
    assert result["matched"] == 2
    assert [(b["type"], b["ambiguous"]) for b in result["breaks"]] == [
        ("amount_mismatch", True),
        ("missing_in_source", True),
    ]


def test_ambiguity_stays_inside_its_group():
    other = ("0xother", "0xa", "0xb")
    breaks = reconcile(records(10), records(20, 30) + records(5, group=other))["breaks"]
    assert {b["group"][0]: b["ambiguous"] for b in breaks} == {
        "0xother": False,
        "0xtx": True,
    }


# Safety


def test_currencies_never_match_each_other():
    types = [b[0] for b in summary(records(5, currency="USD"), records(5))]
    assert sorted(types) == ["missing_in_ledger", "missing_in_source"]


@pytest.mark.parametrize("amount", [5.0, "5", True, None])
def test_amounts_must_be_integers(amount):
    with pytest.raises(TypeError):
        reconcile(records(amount), [])


def test_input_order_never_changes_the_result():
    ledger = records(10, 7, 7, 40, 5) + records(3, 3, group=("0xt2", "0xa", "0xb"))
    source = records(20, 30, 7, 5) + records(3, 9, 8, group=("0xt2", "0xa", "0xb"))
    expected = reconcile(ledger, source)
    assert len(expected["breaks"]) > 3
    rng = random.Random(1)
    for _ in range(200):
        rng.shuffle(ledger)
        rng.shuffle(source)
        assert reconcile(ledger, source) == expected


def test_every_record_is_matched_or_reported_exactly_once():
    rng = random.Random(2)
    for _ in range(500):
        ledger = records(*[rng.randint(0, 4) for _ in range(rng.randint(0, 6))])
        source = records(*[rng.randint(0, 4) for _ in range(rng.randint(0, 6))])
        result = reconcile(ledger, source)
        for side, name in ((ledger, "ledger_amount"), (source, "source_amount")):
            reported = [b[name] for b in result["breaks"] if b[name] is not None]
            assert result["matched"] + len(reported) == len(side)
