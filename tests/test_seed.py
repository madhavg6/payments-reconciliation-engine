"""Seed tests against a fake in-memory Stripe. No network."""

from types import SimpleNamespace

import pytest
import stripe

import seed_stripe
from seed_stripe import CHARGES, REFUNDS, SEED_KEY, check_plan, seed


class FakeService:
    """Stores objects like Stripe does. Can fail before the Nth create."""

    def __init__(self, prefix, log):
        self.prefix, self.log = prefix, log
        self.items, self.fail_at, self.error = [], None, None

    def list(self, params):
        found = [SimpleNamespace(to_dict=lambda item=item: item) for item in self.items]
        return SimpleNamespace(auto_paging_iter=lambda: iter(found))

    def create(self, params, options):
        if self.fail_at == len(self.items):
            self.fail_at = None
            raise self.error
        item = {
            "id": f"{self.prefix}_{len(self.items)}",
            "status": "succeeded",
            "currency": "usd",
        } | params
        self.items.append(item)
        self.log.append((params["metadata"][SEED_KEY], options["idempotency_key"]))
        return SimpleNamespace(to_dict=lambda: item)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("STRIPE_KEY", "sk_test_fake")
    monkeypatch.setattr(seed_stripe.time, "sleep", lambda _: None)
    log = []
    v1 = SimpleNamespace(
        payment_intents=FakeService("pi", log),
        refunds=FakeService("re", log),
        balance=SimpleNamespace(retrieve=lambda: SimpleNamespace(livemode=False)),
    )
    return SimpleNamespace(v1=v1, log=log)


def test_plan_totals():
    assert check_plan() == (1_744_602, 16_844)


def test_changed_plan_stops():
    with pytest.raises(RuntimeError):
        check_plan(charges=CHARGES[:-1] + [999_998])
    with pytest.raises(RuntimeError):
        check_plan(refunds=REFUNDS[:-1])


def test_refunds_never_exceed_their_charge():
    for number in {charge for charge, _ in REFUNDS}:
        refunded = sum(amount for charge, amount in REFUNDS if charge == number)
        assert refunded <= CHARGES[number - 1]


def test_every_charge_comes_before_any_refund(client):
    assert seed(client) == 55
    kinds = ["charge" in seed_id for seed_id, _ in client.log]
    assert kinds == [True] * 50 + [False] * 5
    methods = [item["payment_method"] for item in client.v1.payment_intents.items]
    assert methods == ["pm_card_visa"] * 45 + ["pm_card_bypassPending"] * 5


def test_create_request_uses_only_supported_parameters(client):
    # Stripe rejects payment_method_types since API version 2026-09-30.
    seed(client)
    for item in client.v1.payment_intents.items:
        assert "payment_method_types" not in item
        assert item["automatic_payment_methods"]["allow_redirects"] == "never"
        assert item["capture_method"] == "automatic"


def test_idempotency_key_changes_only_when_the_request_does():
    key = seed_stripe.idempotency_key
    assert key("id-1", {"a": 1, "b": 2}) == key("id-1", {"b": 2, "a": 1})
    assert key("id-1", {"a": 1}) != key("id-1", {"a": 2})
    assert key("id-1", {"a": 1}) != key("id-2", {"a": 1})


def test_second_run_creates_nothing(client):
    seed(client)
    assert seed(client) == 0
    assert len(client.log) == 55


@pytest.mark.parametrize("service, stop_at", [("payment_intents", 17), ("refunds", 3)])
def test_stopping_partway_creates_only_what_is_missing(client, service, stop_at):
    getattr(client.v1, service).fail_at = stop_at
    getattr(client.v1, service).error = RuntimeError("connection lost")
    with pytest.raises(RuntimeError, match="connection lost"):
        seed(client)
    already = len(client.log)
    assert already == (17 if service == "payment_intents" else 53)

    assert seed(client) == 55 - already
    seed_ids = [seed_id for seed_id, _ in client.log]
    assert len(seed_ids) == len(set(seed_ids)) == 55


def test_rate_limit_is_retried(client):
    client.v1.payment_intents.fail_at = 5
    client.v1.payment_intents.error = stripe.RateLimitError("slow down")
    assert seed(client) == 55


def test_objects_without_a_seed_id_are_ignored(client):
    client.v1.payment_intents.items.append({"id": "pi_other", "metadata": {}})
    assert seed(client) == 55


@pytest.mark.parametrize("change", [{"amount": 1}, {"status": "requires_action"}])
def test_seeded_object_that_does_not_fit_the_plan_stops(client, change):
    seed(client)
    client.v1.payment_intents.items[7].update(change)
    with pytest.raises(RuntimeError, match="recon-v1-charge-08"):
        seed(client)


def test_seed_id_that_exists_twice_stops(client):
    seed(client)
    client.v1.payment_intents.items.append(client.v1.payment_intents.items[0])
    with pytest.raises(RuntimeError, match="exists twice"):
        seed(client)


def test_live_key_is_refused_before_any_write(client, monkeypatch):
    monkeypatch.setenv("STRIPE_KEY", "sk_live_fake")
    with pytest.raises(SystemExit):
        seed(client)
    assert client.log == []


def test_live_account_is_refused(client):
    client.v1.balance.retrieve = lambda: SimpleNamespace(livemode=True)
    with pytest.raises(RuntimeError, match="live-mode"):
        seed(client)
    assert client.log == []
