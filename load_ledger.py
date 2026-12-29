"""Post saved raw data to Postgres, check it is complete, then reconcile.

Usage: python load_ledger.py    (run.py does the same and records the run)

The ledger side is always read back from Postgres. The check side comes from the
raw Alchemy and Stripe balance transaction files.
"""

import json
import time
from collections import Counter
from contextlib import contextmanager

import alchemy
import etherscan
import ledger
import stripe_ingest
from ingest_usdc import DATA
from matcher import reconcile
from normalize import from_alchemy, from_etherscan, from_stripe
from raw_store import load_chunks

BLOCKS = 100


@contextmanager
def timed(stages, name):
    """Record how long a block took, even if it fails."""
    started = time.perf_counter()
    try:
        yield
    finally:
        stages[name] = time.perf_counter() - started


def covers_range(chunks, start, end):
    """True if the chunks hold every block from start to end exactly once."""
    blocks = [b for c in chunks for b in range(c["start"], c["end"] + 1)]
    return sorted(blocks) == list(range(start, end + 1))


def count_records(records):
    return Counter((r["currency"], r["group"], r["amount"]) for r in records)


def load_usdc_files(blocks, base=DATA):
    folder = base / f"blocks_{blocks}"
    saved = json.loads((folder / "range.json").read_text())
    chunks = {n: load_chunks(folder / f"{n}.jsonl") for n in ("etherscan", "alchemy")}
    rows = [r for c in chunks["etherscan"] for r in etherscan.rows_from_chunk(c)]
    logs = [r for c in chunks["alchemy"] for r in alchemy.logs_from_chunk(c)]
    covered = {n: covers_range(c, saved["start"], saved["end"]) for n, c in chunks.items()}
    return saved["start"], saved["end"], rows, logs, covered


def load_stripe_files(base=DATA):
    """Read the saved snapshot without ever fetching from Stripe."""
    folder = base / "stripe"
    cutoff = json.loads((folder / "cutoff.json").read_text())["cutoff"]
    data = {}
    for name in stripe_ingest.LISTS:
        path = folder / f"{name}.jsonl"
        if not path.exists():
            raise RuntimeError(f"{path.name} is missing. Run stripe_ingest.py")
        data[name], _ = stripe_ingest.ingest_list(path, name, cutoff, send=no_network)
    return cutoff, data


def excluded_net(transactions, excluded):
    """Return the USD net of the balance transactions that were not posted.

    Payouts, for example, are not in the ledger but do lower Stripe's balance.
    """
    ids = {record["group"][0] for record in excluded}
    return sum(t["net"] for t in transactions if t["id"] in ids and t["currency"] == "usd")


def no_network(*_args):
    raise RuntimeError("The saved Stripe data is incomplete. Run stripe_ingest.py")


def evaluate(conn, schema, base=DATA, stages=None):
    """Post, check, and reconcile. Return everything found, without judging it."""
    stages = {} if stages is None else stages
    checks = []

    def check(label, passed):
        checks.append(("PASS" if passed else "FAIL", label))

    with timed(stages, "read files"):
        start, end, rows, logs, covered = load_usdc_files(BLOCKS, base)
        cutoff, data = load_stripe_files(base)
        transactions = data["balance_transactions"]
        parts = from_stripe(data["charges"], data["refunds"], transactions, cutoff)

    with timed(stages, "post"):
        ledger.create_schema(conn, schema)
        stripe_posts = ledger.stripe_postings(parts["ledger"], transactions)
        postings = ledger.usdc_postings(rows) + stripe_posts
        new = ledger.post(conn, schema, postings)

    with timed(stages, "completeness"):
        usdc, per_block = ledger.read_usdc(conn, schema, start, end)
        stripe = ledger.read_stripe(conn, schema)
        kinds = ledger.count_kinds(conn, schema)
        for name, complete in covered.items():
            check(f"{name} file has every block {start}-{end}", complete)
        raw_per_block = Counter(int(row["blockNumber"]) for row in rows)
        check(f"Postgres and raw counts agree in all {end - start + 1} blocks",
              per_block == raw_per_block)
        check(f"USDC records equal the raw file ({len(usdc)} and {len(rows)})",
              count_records(usdc) == count_records(from_etherscan(rows)))
        check(f"Stripe records equal the raw files ({len(stripe)} and {len(parts['ledger'])})",
              count_records(stripe) == count_records(parts["ledger"]))
        fees = sum(p["kind"] == "fee" for p in stripe_posts)
        posted_fees = kinds.get(("stripe", "fee"), 0)
        check(f"Stripe fees in Postgres {posted_fees}, raw file {fees}", posted_fees == fees)

        balance, newer = stripe_ingest.fetch_balance(cutoff)
        net = ledger.account_balance(conn, schema, "stripe_balance", "USD")
        not_posted_net = excluded_net(transactions, parts["excluded"])
        if newer:
            checks.append(("SKIP", "Stripe balance: there is activity after the cutoff,"
                           " so the current balance cannot be compared"))
        else:
            total = balance.get("USD", 0)
            check(f"Stripe balance: ledger net {net} + excluded net {not_posted_net}"
                  f" = {net + not_posted_net}, Balance API {total}",
                  net + not_posted_net == total)

    with timed(stages, "reconcile"):
        results = {
            "USDC": reconcile(usdc, from_alchemy(logs)),
            "Stripe": reconcile(stripe, parts["source"]),
        }
    return {
        "start_block": start,
        "end_block": end,
        "stripe_cutoff": cutoff,
        "stripe": data,
        "records": len(rows) + len(logs) + sum(len(items) for items in data.values()),
        "posted": (new, len(postings) - new),
        "not_posted": {
            "awaiting": len(parts["awaiting"]),
            "excluded": len(parts["excluded"]),
            "net of excluded balance transactions, in cents": not_posted_net,
        },
        "checks": checks,
        "results": results,
        "matched": sum(r["matched"] for r in results.values()),
        "breaks": [b for r in results.values() for b in r["breaks"]],
    }


def find_problem(outcome):
    """Return why the outcome is not a clean pass, or None."""
    statuses = [status for status, _ in outcome["checks"]]
    if "FAIL" in statuses:
        return "A completeness check failed, so do not trust these results"
    if outcome["breaks"]:
        return f"Reconciliation found {len(outcome['breaks'])} breaks"
    if "SKIP" in statuses:
        return "A completeness check could not run, so this is not a full pass"
    return None


def print_outcome(outcome):
    new, already = outcome["posted"]
    print(f"\nPosted to Postgres: {new} new, {already} already there")
    print("Completeness")
    for status, label in outcome["checks"]:
        print(f"  {status}  {label}")
    for part, count in outcome["not_posted"].items():
        print(f"        Stripe objects not posted, {part}: {count}")
    print("Reconciliation (ledger side read from Postgres)")
    for name, result in outcome["results"].items():
        print(f"  {name}: matched {result['matched']}, breaks {len(result['breaks'])}")
        for b in result["breaks"]:
            print(f"    {b}")


def run(conn, schema):
    """Print everything found, then raise unless it was a clean pass."""
    outcome = evaluate(conn, schema)
    print_outcome(outcome)
    problem = find_problem(outcome)
    if problem:
        raise RuntimeError(problem)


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
