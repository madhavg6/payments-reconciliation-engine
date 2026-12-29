"""Ingest Stripe charges, refunds, and balance transactions.

One cutoff time is saved on the first run and used for all three lists. Raw
pages are saved unchanged, one per line, and later runs reuse them.
"""

import json
import os
import time
from collections import defaultdict
from pathlib import Path

import requests
import stripe

from config import get_secret, redact
from http_util import Retryable, fetch
from normalize import from_stripe
from raw_store import append_chunk, load_chunks

FOLDER = Path(__file__).with_name("data") / "stripe"
URL = "https://api.stripe.com/v1/"
LISTS = ("charges", "refunds", "balance_transactions")
PAGE_SIZE = 100  # Stripe's maximum
CUTOFF_AGE = 60  # Seconds. Avoids objects that are still being written.


def send_page(name, cutoff, after):
    params = {"limit": PAGE_SIZE, "created[lte]": cutoff}
    if after:
        params["starting_after"] = after
    return send_get(name, params)


def send_get(name, params):
    return requests.get(
        URL + name,
        params=params,
        headers={
            "Authorization": f"Bearer {get_secret('STRIPE_KEY')}",
            "Stripe-Version": stripe.api_version,
        },
        timeout=60,
    )


def parse_page(text, name, cutoff):
    """Return (items, has_more), or raise if the page is not what we asked for."""
    try:
        # Exchange rates are the only decimals. Keep them as text, not floats.
        body = json.loads(text, parse_float=str)
    except json.JSONDecodeError:
        raise Retryable("response is not complete JSON") from None
    if body.get("object") != "list" or type(body.get("has_more")) is not bool:
        raise RuntimeError(f"Stripe {name}: response is not a list")
    items = body["data"]
    if body["has_more"] and not items:
        raise RuntimeError(f"Stripe {name}: empty page but has_more is true")
    for item in items:
        if item["created"] > cutoff:
            raise RuntimeError(f"Stripe {name}: {item['id']} is after the cutoff")
        if item.get("livemode"):
            raise RuntimeError(f"Stripe {name}: {item['id']} is live-mode data")
    return items, body["has_more"]


def load_or_create_cutoff(folder, age=CUTOFF_AGE):
    """Choose the cutoff once, "age" seconds ago. Later runs reuse it."""
    path = folder / "cutoff.json"
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"cutoff": int(time.time()) - age}))
        os.replace(temp, path)
    return json.loads(path.read_text())["cutoff"]


def wait_out_cutoff(cutoff, now=time.time, sleep=time.sleep):
    """Wait until the cutoff is CUTOFF_AGE seconds old. Return the wait."""
    wait = max(0, cutoff + CUTOFF_AGE - now())
    sleep(wait)
    return wait


def ingest_list(path, name, cutoff, send=send_page, sleep=time.sleep):
    """Save every page not saved yet. Return (all items, new pages)."""
    items, more, new = [], True, 0
    chunks = load_chunks(path)
    if [chunk["start"] for chunk in chunks] != list(range(len(chunks))):
        raise RuntimeError(f"{path} is missing a page")
    for chunk in chunks:
        page, more = parse_page(chunk["bodies"][0], name, cutoff)
        items += page
    number = len(chunks)
    while more:
        after = items[-1]["id"] if items else None
        text, (page, more) = fetch(
            lambda: send(name, cutoff, after),
            lambda body: parse_page(body, name, cutoff),
            sleep,
        )
        append_chunk(path, number, number, [text])
        items += page
        number, new = number + 1, new + 1
    if len({item["id"] for item in items}) != len(items):
        raise RuntimeError(f"Stripe {name}: the same ID was returned twice")
    return items, new


def parse_balance(text):
    """Return {currency: available + pending} from a Balance API response."""
    body = json.loads(text)
    if body.get("object") != "balance" or body.get("livemode") is not False:
        raise RuntimeError("Stripe balance: not a sandbox balance")
    totals = defaultdict(int)
    for row in body["available"] + body["pending"]:
        totals[row["currency"].upper()] += row["amount"]
    return dict(totals)


def fetch_balance(cutoff):
    """Return (current balance, True if anything happened after the cutoff).

    Stripe has no balance as of a past time, so the two are only comparable
    when no balance transaction is newer than the cutoff.
    """
    _, balance = fetch(lambda: send_get("balance", {}), parse_balance)
    newer = {"limit": 1, "created[gt]": cutoff}
    _, body = fetch(lambda: send_get("balance_transactions", newer), json.loads)
    if body.get("object") != "list":
        raise RuntimeError("Stripe balance_transactions: response is not a list")
    return balance, bool(body["data"])


def balance_totals(transactions):
    """Return {type: [count, gross, fee, net]}. Stop if gross - fee != net."""
    totals = defaultdict(lambda: [0, 0, 0, 0])
    for t in transactions:
        if t["amount"] - t["fee"] != t["net"]:
            raise RuntimeError(f"{t['id']}: gross - fee does not equal net")
        row = totals[t["currency"].upper(), t["type"]]
        for i, value in enumerate((1, t["amount"], t["fee"], t["net"])):
            row[i] += value
    return dict(totals)


def print_report(data, cutoff):
    transactions = data["balance_transactions"]
    parts = from_stripe(data["charges"], data["refunds"], transactions, cutoff)
    if not transactions:
        raise RuntimeError("No balance transactions. Was the sandbox seeded?")

    print(f"\nTo post {len(parts['ledger'])}, to check against {len(parts['source'])}")

    print("\nBalance transactions, in cents (fees are not independently checked)")
    print(f"  {'type':<18} {'count':>5} {'gross':>9} {'fee':>7} {'net':>9}")
    totals = balance_totals(transactions)
    for (currency, kind), row in sorted(totals.items()):
        print(f"  {currency + ' ' + kind:<18} {row[0]:>5} {row[1]:>9} {row[2]:>7} {row[3]:>9}")
    for currency in sorted({key[0] for key in totals}):
        rows = [row for key, row in totals.items() if key[0] == currency]
        count, gross, fee, net = (sum(column) for column in zip(*rows))
        print(f"  {currency + ' total':<18} {count:>5} {gross:>9} {fee:>7} {net:>9}")
        print(f"  gross - fee = net: {gross} - {fee} = {net}: {gross - fee == net}")

    for status in ("available", "pending"):
        print(f"  status {status}: {sum(t['status'] == status for t in transactions)}")

    amount = sum(record["amount"] for record in parts["awaiting"])
    print(f"\nAwaiting a balance transaction: {len(parts['awaiting'])}, {amount} cents")
    print(f"Excluded or unsupported: {len(parts['excluded'])}")
    groups = defaultdict(list)
    for record in parts["excluded"]:
        groups[record["reason"], record["currency"]].append(record["amount"])
    for (reason, currency), amounts in sorted(groups.items()):
        print(f"  {reason}: {len(amounts)}, {sum(amounts)} {currency}")


def ingest_all(folder, cutoff):
    data = {}
    for name in LISTS:
        data[name], new = ingest_list(folder / f"{name}.jsonl", name, cutoff)
        print(f"Stripe {name}: {len(data[name])} objects, {new} new pages")
    return data


def main():
    cutoff = load_or_create_cutoff(FOLDER)
    print(f"Cutoff: {cutoff}")
    print_report(ingest_all(FOLDER, cutoff), cutoff)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(redact(f"FAILED: {type(error).__name__}: {error}")) from None
