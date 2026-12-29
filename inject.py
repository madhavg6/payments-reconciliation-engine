"""Plant known errors in a copy of the data and score the matcher.

Usage: python inject.py              score every seed, offline
       python inject.py --postgres   also run one seed through a temporary schema

HOW A DETECTION IS JUDGED (fixed before any scoring was run)

The answer key records what was actually done to the data:
  missing_in_ledger   a ledger row was removed         (None, its amount)
  missing_in_source   a source row was removed         (its amount, None)
  duplicate           an extra ledger row was added    (its amount, None)
  amount_mismatch     a ledger amount was changed      (new amount, old amount)

Correct: a reported break has the same currency, group, type, ledger amount, and
source amount as a planted error. Each reported break can satisfy one planted
error, and each planted error can be satisfied once.
  precision of a type = correct / reported with that type
  recall of a type    = correct / planted with that type

Detected, whatever the label: within one group, the smaller of the number of
errors planted and the number of breaks reported.

The key is written to disk before matching, and read back only after the
matcher's output has been written. The matcher receives plain records only.

LIMITATIONS

- The easy set only shows that the matcher follows its own rules. Neither set
  measures real-world accuracy, and the hard totals depend on the mix of cases.
- Leftovers are paired in amount order, not by closeness. With a missing row and
  a wrong amount in one group, the wrong two rows are often paired.
- A Stripe charge posted twice, the second time with a wrong amount, is called
  missing_in_source although its ID does exist in the source. The rule looks for
  the exact amount, not the ID.
- Planted wrong amounts are mostly within 10% of the original. A matcher that
  paired the closest amounts would therefore look better on this test than it
  might on real errors, such as a wrong decimal place or a swapped amount.
"""

import argparse
import json
import random
import uuid
from collections import Counter, defaultdict

from psycopg import sql

import ledger
import load_ledger
import run
import stripe_ingest
from ingest_usdc import DATA
from matcher import reconcile
from normalize import from_alchemy, from_etherscan, from_stripe

SEEDS = range(1, 31)
TYPES = ("missing_in_ledger", "missing_in_source", "duplicate", "amount_mismatch")
OUTPUT = DATA / "inject"


# Ways to break one group. Each changes the two amount lists in place and
# returns the truth as [(type, ledger_amount, source_amount)]. "a" is the amount
# to break. "b" is a second, different amount, in groups that have one.


def wrong_amount(rng, amount, taken, largest=None):
    """Return a changed amount with the same sign that the group does not have."""
    size = largest or max(1, abs(amount) // 10)
    while True:
        new = amount + rng.choice((-1, 1)) * rng.randint(1, size)
        if new not in taken and (new < 0) == (amount < 0):
            return new
        size += largest is None


def remove_from_ledger(rng, led, src, a, b):
    led.remove(a)
    return [("missing_in_ledger", None, a)]


def remove_from_source(rng, led, src, a, b):
    src.remove(a)
    return [("missing_in_source", a, None)]


def add_copy(rng, led, src, a, b):
    led.append(a)
    return [("duplicate", a, None)]


def change_amount(rng, led, src, a, b, largest=None):
    new = wrong_amount(rng, a, led + src, largest)
    led.remove(a)
    led.append(new)
    return [("amount_mismatch", new, a)]


def change_by_one_unit(rng, led, src, a, b):
    return change_amount(rng, led, src, a, b, largest=1)


def missing_and_wrong(rng, led, src, a, b):
    return remove_from_ledger(rng, led, src, a, b) + change_amount(rng, led, src, b, a)


def copy_and_wrong(rng, led, src, a, b):
    return add_copy(rng, led, src, a, b) + change_amount(rng, led, src, b, a)


def copy_and_missing(rng, led, src, a, b):
    return add_copy(rng, led, src, a, b) + remove_from_ledger(rng, led, src, b, a)


def two_wrong(rng, led, src, a, b):
    return change_amount(rng, led, src, a, b) + change_amount(rng, led, src, b, a)


def missing_on_both_sides(rng, led, src, a, b):
    """Two different rows, one lost from each side."""
    return remove_from_ledger(rng, led, src, a, b) + remove_from_source(rng, led, src, b, a)


def copy_with_wrong_amount(rng, led, src, a, b):
    new = wrong_amount(rng, a, led + src)
    led.append(new)
    return [("duplicate", new, None)]


BASIC = (remove_from_ledger, remove_from_source, add_copy, change_amount)

# (case name, currency, kind of group, change, groups per seed)
EASY = [
    (f"{change.__name__}", currency, "single", change, count)
    for currency, count in (("USDC", 10), ("USD", 3))
    for change in BASIC
]
HARD = [(f"identical: {c.__name__}", "USDC", "identical", c, 2) for c in BASIC] + [
    ("one unit", "USDC", "single", change_by_one_unit, 3),
    ("one unit", "USD", "single", change_by_one_unit, 3),
    ("missing + wrong amount", "USDC", "several", missing_and_wrong, 3),
    ("copy + wrong amount", "USDC", "several", copy_and_wrong, 3),
    ("copy + missing", "USDC", "several", copy_and_missing, 3),
    ("two wrong amounts", "USDC", "several", two_wrong, 3),
    ("missing on both sides", "USDC", "several", missing_on_both_sides, 3),
    ("copy with wrong amount", "USD", "single", copy_with_wrong_amount, 3),
]
SETS = {"easy": EASY, "hard": HARD}


def to_groups(records_by_side):
    groups = defaultdict(lambda: ([], []))
    for side, records in enumerate(records_by_side):
        for r in records:
            groups[r["currency"], r["group"]][side].append(r["amount"])
    return groups


def to_records(groups, side):
    return [
        {"currency": currency, "group": group, "amount": amount}
        for (currency, group), sides in groups.items()
        for amount in sides[side]
    ]


def kind_of_group(amounts):
    if len(amounts) == 1:
        return "single"
    return "identical" if len(set(amounts)) < len(amounts) else "several"


def plant(clean_ledger, clean_source, cases, rng):
    """Return (ledger, source, answer key). The inputs are not changed."""
    groups = to_groups((clean_ledger, clean_source))
    pools = defaultdict(list)
    for key, (led, src) in sorted(groups.items()):
        # A group with a real break is never used, so real and planted breaks
        # cannot be confused.
        if Counter(led) == Counter(src):
            pools[key[0], kind_of_group(led)].append(key)
    needed = Counter()
    for _, currency, kind, _, count in cases:
        needed[currency, kind] += count
    short = [
        f"{currency} {kind}: needs {count}, has {len(pools[currency, kind])}"
        for (currency, kind), count in needed.items()
        if len(pools[currency, kind]) < count
    ]
    if short:
        raise RuntimeError(f"Too few groups to plant every error. {'; '.join(short)}")
    for pool in pools.values():
        rng.shuffle(pool)

    answers = []
    for name, currency, kind, change, count in cases:
        for _ in range(count):
            key = pools[currency, kind].pop()
            led, src = groups[key]
            amounts = sorted(set(led))
            if kind == "identical":
                a, b = max(amounts, key=lambda x: (led.count(x), x)), None
            else:
                a, b = (rng.sample(amounts, 2) + [None])[:2] if len(amounts) > 1 else (amounts[0], None)
            for error, ledger_amount, source_amount in change(rng, led, src, a, b):
                answers.append(
                    {
                        "case": name,
                        "currency": currency,
                        "group": key[1],
                        "type": error,
                        "ledger_amount": ledger_amount,
                        "source_amount": source_amount,
                    }
                )
    return to_records(groups, 0), to_records(groups, 1), answers


def identity(item):
    fields = ("currency", "type", "ledger_amount", "source_amount")
    return tuple(item["group"]), *(item[field] for field in fields)


def score(answers, breaks):
    """Mark every planted error and reported break. See the rules at the top."""
    unused = Counter(identity(b) for b in breaks)
    planted = []
    for answer in answers:
        correct = unused[identity(answer)] > 0
        unused[identity(answer)] -= correct
        planted.append(answer | {"correct": correct, "detected": correct})

    wanted = Counter(identity(a) for a in answers)
    reported = []
    for b in breaks:
        correct = wanted[identity(b)] > 0
        wanted[identity(b)] -= correct
        reported.append(b | {"correct": correct})

    # A wrong label still counts as detected while its group has breaks left.
    left = Counter(tuple(b["group"]) for b in reported if not b["correct"])
    for item in planted:
        if not item["correct"] and left[tuple(item["group"])] > 0:
            left[tuple(item["group"])] -= 1
            item["detected"] = True
    return planted, reported


def data_folder():
    """Prefer the original data, so scores stay comparable after a --fresh run."""
    original = DATA / f"blocks_{load_ledger.BLOCKS}"
    return DATA if original.is_dir() else run.newest_complete_folder()


def load_clean(base):
    """Return the raw USDC rows and the clean normalized records of both sides."""
    _, _, rows, logs, _ = load_ledger.load_usdc_files(load_ledger.BLOCKS, base)
    cutoff, data = load_ledger.load_stripe_files(base)
    parts = from_stripe(
        data["charges"], data["refunds"], data["balance_transactions"], cutoff
    )
    return rows, from_etherscan(rows) + parts["ledger"], from_alchemy(logs) + parts["source"]


def run_seed(name, seed, clean_ledger, clean_source):
    """Plant, match, then score. The key only meets the breaks on disk."""
    folder = OUTPUT / name
    folder.mkdir(parents=True, exist_ok=True)
    key_path = folder / f"seed_{seed:02d}.key.json"
    breaks_path = folder / f"seed_{seed:02d}.breaks.json"

    rng = random.Random(f"{name}-{seed}")
    bad_ledger, bad_source, answers = plant(clean_ledger, clean_source, SETS[name], rng)
    key_path.write_text(json.dumps(answers, indent=1))
    del answers

    breaks_path.write_text(json.dumps(reconcile(bad_ledger, bad_source)["breaks"], indent=1))
    return score(json.loads(key_path.read_text()), json.loads(breaks_path.read_text()))


def ratio(part, whole):
    return f"{part / whole:7.1%}" if whole else "    n/a"


def print_scores(name, by_seed):
    planted = [p for planted, _ in by_seed.values() for p in planted]
    reported = [r for _, reported in by_seed.values() for r in reported]
    print(f"\n{name.upper()} SET: {len(by_seed)} seeds, {len(planted)} errors planted")
    print(f"  {'type':<20}{'planted':>8}{'reported':>9}{'correct':>8}{'precision':>10}{'recall':>8}")
    for currency in ("USDC", "USD", None):
        for kind in TYPES if currency else (None,):
            p = [x for x in planted if currency in (None, x["currency"]) and kind in (None, x["type"])]
            r = [x for x in reported if currency in (None, x["currency"]) and kind in (None, x["type"])]
            correct = sum(x["correct"] for x in p)
            label = f"{currency} {kind}" if currency else "all"
            print(f"  {label:<24}{len(p):>4}{len(r):>9}{correct:>8}"
                  f"{ratio(correct, len(r)):>10}{ratio(correct, len(p)):>8}")
    detected = sum(p["detected"] for p in planted)
    print(f"  detected, any label: {detected} of {len(planted)} planted"
          f" ({ratio(detected, len(planted)).strip()});"
          f" {len(reported) - detected} reported breaks match no planted error")
    damaged = {(seed, tuple(p["group"])) for seed, (ps, _) in by_seed.items() for p in ps}
    noticed = {(seed, tuple(r["group"])) for seed, (_, rs) in by_seed.items() for r in rs}
    print(f"  damaged groups with at least one break: {len(damaged & noticed)} of"
          f" {len(damaged)} ({ratio(len(damaged & noticed), len(damaged)).strip()})")
    recalls = [sum(p["correct"] for p in ps) / len(ps) for ps, _ in by_seed.values()]
    print(f"  recall per seed: lowest {min(recalls):.1%}, highest {max(recalls):.1%}")

    print("  ambiguous flag on reported breaks:")
    for flag in (True, False):
        r = [x for x in reported if x["ambiguous"] is flag]
        correct = sum(x["correct"] for x in r)
        print(f"    ambiguous={flag!s:<6} {len(r):>4} reported, {correct:>4} correct"
              f" ({ratio(correct, len(r)).strip()})")

    print(f"  {'case':<32}{'planted':>8}{'correct':>8}{'detected':>9}")
    for case in dict.fromkeys(f"{p['currency']} {p['case']}" for p in planted):
        p = [x for x in planted if f"{x['currency']} {x['case']}" == case]
        print(f"  {case:<32}{len(p):>8}{sum(x['correct'] for x in p):>8}"
              f"{sum(x['detected'] for x in p):>9}")


def print_failures(by_seed, how_many=3):
    """Show the first failed group of each case, up to how_many cases."""
    shown = set()
    for seed, (planted, reported) in by_seed.items():
        for item in planted:
            if item["correct"] or item["case"] in shown or len(shown) == how_many:
                continue
            shown.add(item["case"])
            print(f"\n  seed {seed}, {item['currency']}, case: {item['case']},"
                  f" id {item['group'][0][:14]}")
            for label, items in (("planted", planted), ("reported", reported)):
                for x in items:
                    if x["group"] == item["group"]:
                        flag = f" ambiguous={x['ambiguous']}" if label == "reported" else ""
                        print(f"    {label:<9}{x['type']:<18} ledger={x['ledger_amount']}"
                              f" source={x['source_amount']}{flag}")


def print_blind_spot(clean_ledger, clean_source):
    """Remove the same record from both sides."""
    print("\nBLIND SPOT: the same record is missing from both sides")
    for currency in ("USDC", "USD"):
        i = next(i for i, r in enumerate(clean_ledger) if r["currency"] == currency)
        lost = clean_ledger[i]
        led = clean_ledger[:i] + clean_ledger[i + 1 :]
        src = list(clean_source)
        src.remove(lost)
        breaks = len(reconcile(led, src)["breaks"])
        counts = load_ledger.count_records(led) == load_ledger.count_records(clean_ledger)
        print(f"  {currency}: matcher reports {breaks} breaks;"
              f" ledger still equals the raw file: {counts}")


def end_to_end(seed, rows, clean_ledger, clean_source):
    """Post one seed's corrupted ledger to a temporary schema and match from there."""
    blocks = {row["hash"].lower(): row["blockNumber"] for row in rows}
    span = [int(b) for b in blocks.values()]
    schema = f"recon_inject_{uuid.uuid4().hex[:12]}"
    print(f"\nPOSTGRES: seed {seed}, temporary schema")
    with ledger.connect() as conn:
        ledger.create_schema(conn, schema)
        try:
            for name, cases in SETS.items():
                rng = random.Random(f"{name}-{seed}")
                led, src, _ = plant(clean_ledger, clean_source, cases, rng)
                usdc = ledger.usdc_postings(
                    {
                        "hash": r["group"][0],
                        "from": r["group"][1],
                        "to": r["group"][2],
                        "value": str(r["amount"]),
                        "blockNumber": blocks[r["group"][0]],
                    }
                    for r in led
                    if r["currency"] == "USDC"
                )
                stripe = ledger.stripe_postings([r for r in led if r["currency"] == "USD"], [])
                try:
                    ledger.post(conn, schema, stripe)
                    print(f"  {name}: Stripe copies with the same ID were accepted")
                except RuntimeError as error:
                    print(f"  {name}: normal posting refuses Stripe copies: {error}")
                # Stand in for a bug that posts one charge under two ledger IDs.
                seen = Counter()
                for posting in stripe:
                    seen[posting["id"]] += 1
                    posting["id"] += f":{seen[posting['id']]}"

                with ledger.transaction(conn, schema):
                    conn.execute("DELETE FROM entries")
                    conn.execute("DELETE FROM transactions")
                ledger.post(conn, schema, usdc + stripe)
                posted, _ = ledger.read_usdc(conn, schema, min(span), max(span))
                posted += ledger.read_stripe(conn, schema)
                result = reconcile(posted, src)
                expected = json.loads((OUTPUT / name / f"seed_{seed:02d}.breaks.json").read_text())
                same = Counter(map(identity, result["breaks"])) == Counter(map(identity, expected))
                print(f"  {name}: posted {len(posted)}, matched {result['matched']},"
                      f" breaks {len(result['breaks'])}, same breaks as offline: {same}")
        finally:
            assert schema.startswith("recon_inject_")
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def balance_blind_spot(base):
    """Lose one charge and its balance transaction from the raw files too."""
    cutoff, data = load_ledger.load_stripe_files(base)
    balance, newer = stripe_ingest.fetch_balance(cutoff)
    if newer:
        print("  Stripe Balance API: not comparable, there is activity after the cutoff")
        return
    lost = data["charges"][0]["id"]
    net = sum(t["net"] for t in data["balance_transactions"] if t["source"] != lost)
    print(f"  USD charge lost from both raw files: net {net}, Balance API {balance['USD']},"
          f" caught: {net != balance['USD']}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--postgres", action="store_true")
    args = parser.parse_args()

    base = data_folder()
    print(f"Using the data in {base.name}")
    rows, clean_ledger, clean_source = load_clean(base)
    real = reconcile(clean_ledger, clean_source)
    print(f"Real data before planting: matched {real['matched']}, breaks {len(real['breaks'])}")
    if real["breaks"]:
        raise RuntimeError("Real breaks would mix with planted ones. Investigate them first")

    results = {
        name: {seed: run_seed(name, seed, clean_ledger, clean_source) for seed in SEEDS}
        for name in SETS
    }
    for name, by_seed in results.items():
        print_scores(name, by_seed)
    print("\nFAILURES FROM THE HARD SET")
    print_failures(results["hard"])
    print_blind_spot(clean_ledger, clean_source)
    if args.postgres:
        balance_blind_spot(base)
        end_to_end(SEEDS[0], rows, clean_ledger, clean_source)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"FAILED: {ledger.safe_message(error)}") from None
