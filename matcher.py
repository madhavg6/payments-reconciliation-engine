"""Compare ledger records with source records. Pure functions, no I/O.

Within each group (see normalize.py):
1. Match equal amounts by count. What is left over on each side is a problem.
2. Pair ledger and source leftovers in amount order: amount_mismatch.
3. An unpaired ledger row is a duplicate if the source has that exact amount in
   the group, otherwise missing_in_source.
4. An unpaired source row is missing_in_ledger.

Pairing comes first because one wrong amount is a simpler explanation than two
separate errors. When the evidence also supports another explanation, every
break in the group is marked ambiguous.
"""

from collections import Counter, defaultdict


def count_by_group(records):
    """Return {(currency, group): Counter of amounts}."""
    groups = defaultdict(Counter)
    for record in records:
        if type(record["amount"]) is not int:
            raise TypeError(f"Amount must be an int: {record['amount']!r}")
        groups[record["currency"], record["group"]][record["amount"]] += 1
    return groups


def is_ambiguous(ledger_left, source_left, source_amounts):
    """True if a group's leftovers have more than one reasonable explanation."""
    if not ledger_left or not source_left:
        return False
    # With three or more leftovers, which rows belong together is a guess.
    if len(ledger_left) + len(source_left) > 2:
        return True
    # One against one, but the ledger amount also exists in the source. This is
    # either a wrong amount, or a duplicate plus a missing row.
    return ledger_left[0] in source_amounts


def match_group(ledger_amounts, source_amounts):
    """Return [(type, ledger_amount, source_amount)] and the ambiguous flag."""
    ledger_left = sorted((ledger_amounts - source_amounts).elements())
    source_left = sorted((source_amounts - ledger_amounts).elements())
    pairs = min(len(ledger_left), len(source_left))

    found = [
        ("amount_mismatch", ledger_left[i], source_left[i]) for i in range(pairs)
    ]
    for amount in ledger_left[pairs:]:
        kind = "duplicate" if amount in source_amounts else "missing_in_source"
        found.append((kind, amount, None))
    for amount in source_left[pairs:]:
        found.append(("missing_in_ledger", None, amount))
    return found, is_ambiguous(ledger_left, source_left, source_amounts)


def reconcile(ledger, source):
    """Return {"matched": count, "breaks": [...]}, independent of input order."""
    ledger_groups, source_groups = count_by_group(ledger), count_by_group(source)
    matched, breaks = 0, []
    for key in sorted(ledger_groups.keys() | source_groups.keys()):
        ledger_amounts = ledger_groups.get(key, Counter())
        source_amounts = source_groups.get(key, Counter())
        matched += (ledger_amounts & source_amounts).total()
        found, ambiguous = match_group(ledger_amounts, source_amounts)
        for kind, ledger_amount, source_amount in found:
            breaks.append(
                {
                    "type": kind,
                    "ambiguous": ambiguous,
                    "currency": key[0],
                    "group": key[1],
                    "ledger_amount": ledger_amount,
                    "source_amount": source_amount,
                }
            )
    return {"matched": matched, "breaks": breaks}
