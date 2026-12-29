"""Create 50 fixed charges and 5 refunds in a Stripe sandbox. Safe to re-run.

Usage: python seed_stripe.py            print the plan, change nothing
       python seed_stripe.py --create   create whatever is missing

Every object carries a seed ID in its metadata. Each run lists what already
exists and creates only what is missing. Idempotency keys alone are not enough,
because Stripe can remove them after 24 hours.
"""

import argparse
import hashlib
import json
import random
import time

import stripe

from config import get_secret, redact

# Amounts in cents. Charge N is CHARGES[N - 1].
CHARGES = [
    50, 99, 100, 101, 250, 499, 500, 750, 999, 1000,
    1999, 1999, 1999, 2500, 2500, 1234, 1575, 1850, 2049, 2275,
    2999, 3333, 3450, 3999, 4200, 5000, 5000, 4567, 5495, 6049,
    6789, 7250, 7999, 8125, 8888, 9900, 9999, 10000, 11050, 12345,
    14999, 17525, 19900, 24999, 31415, 49999, 75000, 100000, 250001, 999999,
]  # fmt: skip
# (charge number, cents refunded)
REFUNDS = [(11, 1999), (26, 5000), (38, 2500), (40, 5000), (40, 2345)]
FIRST_AVAILABLE_CHARGE = 46  # From here on, funds skip the pending balance

EXPECTED_CHARGED = 1_744_602
EXPECTED_REFUNDED = 16_844
SEED_KEY = "recon_seed_id"


def charge_id(number):
    return f"recon-v1-charge-{number:02d}"


def refund_id(number):
    return f"recon-v1-refund-{number:02d}"


def check_plan(charges=CHARGES, refunds=REFUNDS):
    """Stop unless the plan is exactly the one that was approved."""
    charged, refunded = sum(charges), sum(amount for _, amount in refunds)
    if (len(charges), charged) != (50, EXPECTED_CHARGED):
        raise RuntimeError(f"Plan has {len(charges)} charges, {charged} cents")
    if (len(refunds), refunded) != (5, EXPECTED_REFUNDED):
        raise RuntimeError(f"Plan has {len(refunds)} refunds, {refunded} cents")
    return charged, refunded


def with_retry(call, sleep=time.sleep):
    """Retry rate limits. The SDK itself retries network and server errors."""
    for attempt in range(5):
        try:
            return call()
        except stripe.RateLimitError:
            if attempt == 4:
                raise
            sleep(2**attempt + random.random())


def find_seeded(service):
    """Return {seed ID: object} for everything this script created before."""
    found = {}
    page = with_retry(lambda: service.list(params={"limit": 100}))
    for item in page.auto_paging_iter():
        item = item.to_dict()
        seed_id = (item.get("metadata") or {}).get(SEED_KEY)
        if seed_id is None:
            continue
        if seed_id in found:
            raise RuntimeError(f"{seed_id} exists twice in Stripe")
        found[seed_id] = item
    return found


def check_object(item, seed_id, amount, statuses):
    """Stop if a seeded object is not what the plan says."""
    actual = (item["amount"], item["currency"])
    if actual != (amount, "usd") or item["status"] not in statuses:
        raise RuntimeError(f"{seed_id} is {actual}, status {item['status']}")
    if item.get("livemode"):
        raise RuntimeError(f"{seed_id} is a live-mode object")


def idempotency_key(seed_id, params):
    """Same request, same key. Stripe rejects a used key with new parameters."""
    text = json.dumps(params, sort_keys=True)
    return f"{seed_id}-{hashlib.sha256(text.encode()).hexdigest()[:16]}"


def create(service, seed_id, params):
    """Send one create request, re-checking the sandbox guard first."""
    get_secret("STRIPE_KEY")
    params = params | {"metadata": {SEED_KEY: seed_id}}
    options = {"idempotency_key": idempotency_key(seed_id, params)}
    return with_retry(lambda: service.create(params=params, options=options)).to_dict()


def seed(client):
    """Create what is missing. Return how many create requests were needed."""
    check_plan()
    if client.v1.balance.retrieve().livemode:
        raise RuntimeError("This is a live-mode account")
    created = 0

    # All charges, including 46-50, come before any refund, so refunds have
    # available funds to draw on.
    charges = find_seeded(client.v1.payment_intents)
    for number, amount in enumerate(CHARGES, start=1):
        seed_id = charge_id(number)
        if seed_id not in charges:
            available = number >= FIRST_AVAILABLE_CHARGE
            params = {
                "amount": amount,
                "currency": "usd",
                "payment_method": "pm_card_bypassPending" if available else "pm_card_visa",
                # Stripe no longer accepts payment_method_types. The test card
                # above makes this a card payment.
                "automatic_payment_methods": {
                    "enabled": True,
                    "allow_redirects": "never",
                },
                "capture_method": "automatic",
                "confirm": True,
            }
            charges[seed_id] = create(client.v1.payment_intents, seed_id, params)
            created += 1
        check_object(charges[seed_id], seed_id, amount, {"succeeded"})

    refunds = find_seeded(client.v1.refunds)
    for number, (charge_number, amount) in enumerate(REFUNDS, start=1):
        seed_id = refund_id(number)
        payment_intent = charges[charge_id(charge_number)]["id"]
        if seed_id not in refunds:
            params = {"payment_intent": payment_intent, "amount": amount}
            refunds[seed_id] = create(client.v1.refunds, seed_id, params)
            created += 1
        check_object(refunds[seed_id], seed_id, amount, {"succeeded", "pending"})
        if refunds[seed_id]["payment_intent"] != payment_intent:
            raise RuntimeError(f"{seed_id} refunds the wrong charge")
    return created


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--create", action="store_true")
    args = parser.parse_args()

    charged, refunded = check_plan()
    print(f"Plan: {len(CHARGES)} charges, {charged} cents")
    print(f"      {len(REFUNDS)} refunds, {refunded} cents")
    if not args.create:
        print("Nothing created. Pass --create to create what is missing.")
        return

    client = stripe.StripeClient(get_secret("STRIPE_KEY"), max_network_retries=3)
    print(f"Create requests sent: {seed(client)}")
    charges = find_seeded(client.v1.payment_intents)
    refunds = find_seeded(client.v1.refunds)
    print(f"In Stripe now: {len(charges)} seeded charges, {len(refunds)} seeded refunds")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(redact(f"FAILED: {type(error).__name__}: {error}")) from None
