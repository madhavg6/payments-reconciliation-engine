"""Tests for planting and scoring. The scorer is tested on hand-written breaks."""

import copy
import random
from collections import Counter

import pytest

import inject
from inject import SETS, plant, score, to_groups


def record(group, amount, currency="USDC"):
    return {"currency": currency, "group": group, "amount": amount}


def clean_data():
    records = [record((f"0xs{i}", "a", "b"), 1000 + i) for i in range(60)]
    for i in range(20):
        group = (f"0xm{i}", "a", "b")
        records += [record(group, 500 + i), record(group, 900 + i), record(group, 70)]
    for i in range(10):
        records += [record((f"0xi{i}", "a", "b"), 5 + i)] * 2
    records += [record((f"ch_{i}",), 2000 + i, "USD") for i in range(20)]
    records += [record((f"re_{i}",), -300 - i, "USD") for i in range(5)]
    return records


def item(kind, ledger_amount, source_amount, group="0xt"):
    return {
        "currency": "USDC",
        "group": [group, "a", "b"],
        "type": kind,
        "ledger_amount": ledger_amount,
        "source_amount": source_amount,
    }


def marks(answers, breaks):
    planted, reported = score(answers, breaks)
    return (
        [(p["correct"], p["detected"]) for p in planted],
        [r["correct"] for r in reported],
    )


# Scoring


def test_exact_match_is_correct():
    error = item("duplicate", 5, None)
    assert marks([error], [error]) == ([(True, True)], [True])


@pytest.mark.parametrize(
    "reported",
    [
        item("missing_in_source", 5, None),
        item("duplicate", 6, None),
    ],
    ids=["wrong-label", "wrong-amount"],
)
def test_wrong_label_or_amount_is_detected_but_not_correct(reported):
    assert marks([item("duplicate", 5, None)], [reported]) == ([(False, True)], [False])


def test_nothing_reported_is_missed():
    assert marks([item("duplicate", 5, None)], []) == ([(False, False)], [])


def test_a_break_in_another_group_is_a_false_alarm():
    other = item("duplicate", 5, None, group="0xother")
    assert marks([item("duplicate", 5, None)], [other]) == ([(False, False)], [False])


def test_one_break_cannot_satisfy_two_errors():
    error = item("duplicate", 5, None)
    planted, reported = marks([error, error], [error])
    assert planted == [(True, True), (False, False)]
    assert reported == [True]


def test_two_errors_reported_as_one_break():
    answers = [item("duplicate", 5, None), item("missing_in_ledger", None, 9)]
    planted, _ = marks(answers, [item("amount_mismatch", 5, 9)])
    assert planted == [(False, True), (False, False)]


# Data folder


def test_scoring_prefers_the_original_data_but_works_without_it(tmp_path, monkeypatch):
    monkeypatch.setattr(inject, "DATA", tmp_path)
    monkeypatch.setattr(inject.run, "newest_complete_folder", lambda: "newest run")
    assert inject.data_folder() == "newest run"
    (tmp_path / "blocks_100").mkdir()
    assert inject.data_folder() == tmp_path


# Planting

@pytest.mark.parametrize("name", SETS)
def test_same_seed_gives_the_same_errors_and_leaves_the_input_alone(name):
    data = clean_data()
    before = copy.deepcopy(data)
    first = plant(data, data, SETS[name], random.Random("x"))
    assert first == plant(data, data, SETS[name], random.Random("x"))
    assert first != plant(data, data, SETS[name], random.Random("y"))
    assert data == before


@pytest.mark.parametrize("name", SETS)
@pytest.mark.parametrize("seed", range(20))
def test_the_key_describes_exactly_what_changed(name, seed):
    clean = clean_data()
    bad_ledger, bad_source, answers = plant(clean, clean, SETS[name], random.Random(seed))
    ledger_change, source_change = Counter(), Counter()
    for a in answers:
        key = (a["currency"], a["group"])
        if a["type"] == "missing_in_source":
            source_change[key, a["ledger_amount"]] -= 1
            continue
        if a["ledger_amount"] is not None:
            ledger_change[key, a["ledger_amount"]] += 1
        if a["source_amount"] is not None:
            ledger_change[key, a["source_amount"]] -= 1

    def counts(records):
        return Counter(((r["currency"], r["group"]), r["amount"]) for r in records)

    for bad, change in ((bad_ledger, ledger_change), (bad_source, source_change)):
        actual = counts(bad)
        actual.subtract(counts(clean))
        assert {k: v for k, v in actual.items() if v} == {k: v for k, v in change.items() if v}


def test_easy_errors_never_share_a_group():
    data = clean_data()
    _, _, answers = plant(data, data, SETS["easy"], random.Random(1))
    assert len({a["group"] for a in answers}) == len(answers)
    assert {len(led) for led, _ in to_groups((data, data)).values()} == {1, 2, 3}


def test_matcher_input_carries_no_hint_of_the_key():
    data = clean_data()
    bad_ledger, bad_source, _ = plant(data, data, SETS["hard"], random.Random(1))
    assert {tuple(r) for r in bad_ledger + bad_source} == {("currency", "group", "amount")}


def test_group_with_a_real_break_is_never_used():
    data = clean_data()
    real = ("0xs0", "a", "b")
    source = [r for r in data if r["group"] != real]
    for seed in range(20):
        _, _, answers = plant(data, source, SETS["easy"], random.Random(seed))
        assert real not in {a["group"] for a in answers}


def test_too_few_groups_stops_with_a_clear_error():
    # Keep 5 of the 10 identical groups. The hard set needs 8.
    dropped = {f"0xi{i}" for i in range(5, 10)}
    data = [r for r in clean_data() if r["group"][0] not in dropped]
    with pytest.raises(RuntimeError, match="USDC identical: needs 8, has 5"):
        plant(data, data, SETS["hard"], random.Random(1))


def test_every_shortage_is_listed():
    with pytest.raises(RuntimeError) as caught:
        plant([], [], SETS["easy"], random.Random(1))
    assert "USDC single: needs 40, has 0" in str(caught.value)
    assert "USD single: needs 12, has 0" in str(caught.value)


@pytest.mark.parametrize("name", SETS)
def test_every_planned_group_is_damaged(name):
    data = clean_data()
    _, _, answers = plant(data, data, SETS[name], random.Random(1))
    planned = sum(count for *_, count in SETS[name])
    assert len({(a["currency"], a["group"]) for a in answers}) == planned
