"""Run the whole pipeline and record the run in Postgres.

Usage: python run.py                 use the newest complete saved data
       python run.py --fresh         fetch new data into data/runs/<UTC time>
       python run.py --resume NAME   finish an interrupted --fresh run

Exits 0 only if every completeness check passed and there are no breaks.
"""

import argparse
import time
from datetime import datetime, timezone
from pathlib import Path

import ingest_usdc
import ledger
import seed_stripe
import stripe_ingest
from ingest_usdc import DATA
from load_ledger import BLOCKS, evaluate, find_problem, print_outcome, timed

RUNS = DATA / "runs"
MARKER = "complete"  # Written last, so a partial folder is never used


# Data folders


def new_folder():
    folder = RUNS / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder.mkdir(parents=True)  # Fails if it exists, so nothing is overwritten
    return folder


def resume_folder(name):
    # Compare with real folder names, so ".." cannot point outside.
    if name not in [folder.name for folder in RUNS.glob("*") if folder.is_dir()]:
        raise SystemExit(f"There is no run folder named {name}")
    return RUNS / name


def newest_complete_folder():
    """Return the newest finished --fresh folder, or the original data folder."""
    complete = sorted(marker.parent for marker in RUNS.glob(f"*/{MARKER}"))
    if complete:
        return complete[-1]
    if (DATA / f"blocks_{BLOCKS}").is_dir():
        return DATA
    raise SystemExit("There is no saved data yet. Run: python run.py --fresh")


def ingest(base, stages):
    """Fetch whatever this folder is missing.

    The Stripe cutoff is set first and Stripe is read last, so the USDC ingest
    uses up the safety margin. Anything created before the run is included.
    """
    stripe_folder, usdc_folder = base / "stripe", base / f"blocks_{BLOCKS}"
    cutoff = stripe_ingest.load_or_create_cutoff(stripe_folder, age=0)
    start, end = ingest_usdc.load_or_create_range(usdc_folder, BLOCKS)
    print(f"Fetching blocks {start} to {end} into {base.name}", flush=True)
    with timed(stages, "etherscan"):
        ingest_usdc.ingest_etherscan(usdc_folder, start, end)
    with timed(stages, "alchemy"):
        ingest_usdc.ingest_alchemy(usdc_folder, start, end)
    with timed(stages, "stripe wait"):
        stripe_ingest.wait_out_cutoff(cutoff)
    with timed(stages, "stripe"):
        stripe_ingest.ingest_all(stripe_folder, cutoff)
    (base / MARKER).touch()


def check_seeds(data):
    """Return a completeness check for the seeded charges and refunds."""
    charges = {
        seed_stripe.charge_id(n): amount
        for n, amount in enumerate(seed_stripe.CHARGES, start=1)
    }
    refunds = {
        seed_stripe.refund_id(n): amount
        for n, (_, amount) in enumerate(seed_stripe.REFUNDS, start=1)
    }
    found = []
    for wanted, items in ((charges, data["charges"]), (refunds, data["refunds"])):
        actual = {
            (item.get("metadata") or {}).get(seed_stripe.SEED_KEY): item["amount"]
            for item in items
        }
        found.append(sum(actual.get(key) == amount for key, amount in wanted.items()))
    passed = found == [len(charges), len(refunds)]
    label = (
        f"Seeded Stripe objects present: {found[0]} of {len(charges)} charges,"
        f" {found[1]} of {len(refunds)} refunds"
    )
    return ("PASS" if passed else "FAIL", label)


# Run history. Each step uses its own connection, because a --fresh ingest is
# long enough for an idle one to be closed.


def start_run(schema, mode, base):
    with ledger.connect() as conn:
        ledger.create_schema(conn, schema)
        with ledger.transaction(conn, schema):
            conn.execute(Path(__file__).with_name("runs.sql").read_text())
            # A killed process cannot record its own failure.
            conn.execute(
                "UPDATE runs SET status = 'failed', finished_at = now(),"
                " error = 'The process stopped without finishing'"
                " WHERE status = 'running' AND started_at < now() - interval '1 hour'"
            )
            return conn.execute(
                "INSERT INTO runs (mode, data_folder) VALUES (%s, %s) RETURNING id",
                (mode, base.name),
            ).fetchone()[0]


def finish_run(schema, run_id, runtime, error, outcome):
    """Save the result and its breaks together. error is None for a pass."""
    outcome = outcome or {}
    breaks = outcome.get("breaks")
    with ledger.connect() as conn, ledger.transaction(conn, schema):
        conn.execute(
            """
            UPDATE runs SET status = %s, finished_at = now(), error = %s,
                runtime_ms = %s, start_block = %s, end_block = %s,
                stripe_cutoff = %s, records = %s, matched = %s, breaks = %s
            WHERE id = %s
            """,
            (
                "failed" if error else "passed",
                error,
                round(runtime * 1000),
                outcome.get("start_block"),
                outcome.get("end_block"),
                outcome.get("stripe_cutoff"),
                outcome.get("records"),
                outcome.get("matched"),
                None if breaks is None else len(breaks),
                run_id,
            ),
        )
        for position, b in enumerate(breaks or [], start=1):
            conn.execute(
                "INSERT INTO run_breaks VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    run_id,
                    position,
                    b["type"],
                    b["ambiguous"],
                    b["currency"],
                    list(b["group"]),
                    b["ledger_amount"],
                    b["source_amount"],
                ),
            )


def print_summary(run_id, error, outcome, stages, runtime):
    if outcome:
        print_outcome(outcome)
        print(f"\nRecords processed {outcome['records']}, matched {outcome['matched']},"
              f" breaks {len(outcome['breaks'])}")
    print("Runtime: " + ", ".join(f"{name} {s:.1f}s" for name, s in stages.items()))
    print(f"Run {run_id} {'FAILED: ' + error if error else 'PASSED'} in {runtime:.1f}s")


def run_pipeline(schema, mode, base):
    """Run every stage and always record how it ended. Return True on a pass."""
    started, stages = time.perf_counter(), {}
    outcome = error = interrupt = None
    run_id = start_run(schema, mode, base)
    print(f"Run {run_id}: {mode} data in {base.name}", flush=True)
    try:
        if mode != "saved":
            ingest(base, stages)
        with ledger.connect() as conn:
            outcome = evaluate(conn, schema, base, stages)
        outcome["checks"].append(check_seeds(outcome["stripe"]))
        error = find_problem(outcome)
    except BaseException as caught:  # Includes Ctrl+C
        error = ledger.safe_message(caught)
        interrupt = caught if isinstance(caught, KeyboardInterrupt) else None
    runtime = time.perf_counter() - started
    finish_run(schema, run_id, runtime, error, outcome)
    print_summary(run_id, error, outcome, stages, runtime)
    if interrupt:
        raise interrupt
    return error is None


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--fresh", action="store_true")
    group.add_argument("--resume", metavar="NAME")
    args = parser.parse_args()
    if args.fresh:
        mode, base = "fresh", new_folder()
    elif args.resume:
        mode, base = "resume", resume_folder(args.resume)
    else:
        mode, base = "saved", newest_complete_folder()
    if not run_pipeline(ledger.SCHEMA, mode, base):
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"FAILED: {ledger.safe_message(error)}") from None
