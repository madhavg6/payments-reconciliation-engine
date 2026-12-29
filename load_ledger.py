"""Post saved raw data to Postgres, check it is complete, then reconcile.

Usage: python load_ledger.py

The ledger side is always read back from Postgres. The check side comes from the
raw Alchemy and Stripe balance transaction files.
"""

import json
import time
from collections import Counter

import alchemy
import etherscan
import ledger
import stripe_ingest
from ingest_usdc import DATA
from matcher import reconcile
from normalize import from_alchemy, from_etherscan, from_stripe
from raw_store import load_chunks

BLOCKS = 100


def covers_range(chunks, start, end):
    """True if the chunks hold every block from start to end exactly once."""
    blocks = [b for c in chunks for b in range(c["start"], c["end"] + 1)]
    return sorted(blocks) == list(range(start, end + 1))


def count_records(records):
    return Counter((r["currency"], r["group"], r["amount"]) for r in records)


def load_usdc_files(blocks):
    folder = DATA / f"blocks_{blocks}"
    saved = json.loads((folder / "range.json").read_text())
    chunks = {n: load_chunks(folder / f"{n}.jsonl") for n in ("etherscan", "alchemy")}
    rows = [r for c in chunks["etherscan"] for r in etherscan.rows_from_chunk(c)]
    logs = [r for c in chunks["alchemy"] for r in alchemy.logs_from_chunk(c)]
    covered = {n: covers_range(c, saved["start"], saved["end"]) for n, c in chunks.items()}
    return saved["start"], saved["end"], rows, logs, covered


def load_stripe_files():
    """Read the saved snapshot without ever fetching from Stripe."""
    folder = stripe_ingest.FOLDER
    cutoff = json.loads((folder / "cutoff.json").read_text())["cutoff"]
    data = {}
    for name in stripe_ingest.LISTS:
        path = folder / f"{name}.jsonl"
        if not path.exists():
            raise RuntimeError(f"{path.name} is missing. Run stripe_ingest.py")
        data[name], _ = stripe_ingest.ingest_list(path, name, cutoff, send=no_network)
    return cutoff, data


def no_network(*_args):
    raise RuntimeError("The saved Stripe data is incomplete. Run stripe_ingest.py")


def timed_post(conn, schema, label, postings):
    started = time.perf_counter()
    new = ledger.post(conn, schema, postings)
    seconds = time.perf_counter() - started
    print(f"Posted {label}: {new} new, {len(postings) - new} already there, {seconds:.1f}s")


def check(results, label, passed):
    print(f"  {'PASS' if passed else 'FAIL'}  {label}")
    results.append(passed)


def print_result(label, result):
    print(f"  {label}: matched {result['matched']}, breaks {len(result['breaks'])}")
    for b in result["breaks"]:
        print(f"    {b}")


def run(conn, schema):
    start, end, rows, logs, covered = load_usdc_files(BLOCKS)
    cutoff, data = load_stripe_files()
    transactions = data["balance_transactions"]
    parts = from_stripe(data["charges"], data["refunds"], transactions, cutoff)

    ledger.create_schema(conn, schema)
    stripe_posts = ledger.stripe_postings(parts["ledger"], transactions)
    timed_post(conn, schema, "USDC", ledger.usdc_postings(rows))
    timed_post(conn, schema, "Stripe", stripe_posts)

    usdc, per_block = ledger.read_usdc(conn, schema, start, end)
    stripe = ledger.read_stripe(conn, schema)
    kinds = ledger.count_kinds(conn, schema)

    print("\nCompleteness")
    results = []
    for name, complete in covered.items():
        check(results, f"{name} file has every block {start}-{end}", complete)
    raw_per_block = Counter(int(row["blockNumber"]) for row in rows)
    check(results, f"Postgres and raw counts agree in all {end - start + 1} blocks",
          per_block == raw_per_block)
    check(results, f"USDC records equal the raw file ({len(usdc)} and {len(rows)})",
          count_records(usdc) == count_records(from_etherscan(rows)))
    check(results, f"Stripe records equal the raw files ({len(stripe)} and {len(parts['ledger'])})",
          count_records(stripe) == count_records(parts["ledger"]))
    fees = sum(p["kind"] == "fee" for p in stripe_posts)
    posted_fees = kinds.get(("stripe", "fee"), 0)
    check(results, f"Stripe fees in Postgres {posted_fees}, raw file {fees}",
          posted_fees == fees)
    for part in ("awaiting", "excluded"):
        print(f"        Stripe objects not posted, {part}: {len(parts[part])}")

    balance, newer = stripe_ingest.fetch_balance(cutoff)
    net = ledger.account_balance(conn, schema, "stripe_balance", "USD")
    if newer:
        print("  SKIP  Stripe balance: there is activity after the cutoff, so the"
              " current balance cannot be compared")
    else:
        check(results, f"Stripe net in Postgres {net}, Balance API {balance.get('USD', 0)}",
              net == balance.get("USD", 0))

    print("\nReconciliation (ledger side read from Postgres)")
    results_by_name = {
        "USDC": reconcile(usdc, from_alchemy(logs)),
        "Stripe": reconcile(stripe, parts["source"]),
    }
    for name, result in results_by_name.items():
        print_result(name, result)
    # Raised last, so a failed check never hides the breaks that explain it.
    if not all(results):
        raise RuntimeError("A completeness check failed, so do not trust these results")
    breaks = sum(len(result["breaks"]) for result in results_by_name.values())
    if breaks:
        raise RuntimeError(f"Reconciliation found {breaks} breaks")

def main():
    started = time.perf_counter()
    with ledger.connect() as conn:
        run(conn, ledger.SCHEMA)
    print(f"\nTotal runtime: {time.perf_counter() - started:.1f}s")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"FAILED: {ledger.safe_message(error)}") from None
