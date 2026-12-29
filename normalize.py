"""Turn raw records into the one format the matcher understands.

A record is {"currency", "group", "amount"}. "group" is everything that
identifies a payment except its amount, and "amount" is an exact integer in the
smallest unit. For USDC the group is (tx_hash, from, to), all lowercase.
"""


def usdc_record(tx_hash, sender, receiver, amount):
    return {
        "currency": "USDC",
        "group": (tx_hash.lower(), sender.lower(), receiver.lower()),
        "amount": amount,
    }


def address_from_topic(topic):
    """Topics are 32 bytes. An address is the last 20, and the rest are zero."""
    if len(topic) != 66 or not topic.startswith("0x" + "0" * 24):
        raise ValueError(f"Topic is not an address: {topic}")
    return "0x" + topic[-40:]


def from_etherscan(rows):
    return [
        usdc_record(row["hash"], row["from"], row["to"], int(row["value"]))
        for row in rows
    ]


def from_alchemy(logs):
    return [
        usdc_record(
            log["transactionHash"],
            address_from_topic(log["topics"][1]),
            address_from_topic(log["topics"][2]),
            int(log["data"], 16),
        )
        for log in logs
    ]


# Stripe

AWAITING_SECONDS = 3600  # Stripe's stated limit for asynchronous capture


def stripe_record(object_id, amount, currency):
    return {"currency": currency.upper(), "group": (object_id,), "amount": amount}


def why_charge_excluded(charge):
    if charge["currency"] != "usd":
        return "charge: not USD"
    if charge["status"] != "succeeded":
        return f"charge: status {charge['status']}"
    if not charge["captured"]:
        return "charge: not captured"
    if charge["amount_captured"] != charge["amount"]:
        return "charge: partial capture"
    if charge["payment_method_details"]["type"] != "card":
        return "charge: not a card payment"
    return None


def why_refund_excluded(refund, excluded_ids):
    if refund["charge"] in excluded_ids:
        return "refund: its charge is excluded"
    if refund["currency"] != "usd":
        return "refund: not USD"
    if refund["status"] not in ("succeeded", "pending"):
        return f"refund: status {refund['status']}"
    return None


def why_transaction_excluded(transaction, excluded_ids):
    if transaction["type"] not in ("charge", "refund"):
        return f"balance transaction: type {transaction['type']}"
    if transaction["currency"] != "usd":
        return "balance transaction: not USD"
    if transaction["source"] in excluded_ids:
        return "balance transaction: its charge or refund is excluded"
    return None


def from_stripe(charges, refunds, transactions, cutoff):
    """Sort Stripe objects into ledger, source, awaiting, and excluded.

    Every input object lands in exactly one of the four. Refund amounts are
    negative on both sides. A charge with no balance transaction yet is awaiting
    for one hour, measured from the saved cutoff so that re-runs agree.
    """
    ledger, source, awaiting, excluded = [], [], [], []
    excluded_ids = set()
    with_transaction = {transaction["source"] for transaction in transactions}

    def exclude(item, reason, amount):
        excluded_ids.add(item["id"])
        excluded.append(
            stripe_record(item["id"], amount, item["currency"]) | {"reason": reason}
        )

    for charge in charges:
        record = stripe_record(charge["id"], charge["amount"], charge["currency"])
        no_transaction = (
            charge["balance_transaction"] is None and charge["id"] not in with_transaction
        )
        reason = why_charge_excluded(charge)
        if reason:
            exclude(charge, reason, charge["amount"])
        elif no_transaction and cutoff - charge["created"] < AWAITING_SECONDS:
            awaiting.append(record)
        else:
            ledger.append(record)

    for refund in refunds:
        record = stripe_record(refund["id"], -refund["amount"], refund["currency"])
        no_transaction = (
            refund["balance_transaction"] is None and refund["id"] not in with_transaction
        )
        reason = why_refund_excluded(refund, excluded_ids)
        if reason:
            exclude(refund, reason, -refund["amount"])
        elif no_transaction and refund["status"] == "pending":
            awaiting.append(record)
        else:
            ledger.append(record)

    for transaction in transactions:
        reason = why_transaction_excluded(transaction, excluded_ids)
        if reason:
            exclude(transaction, reason, transaction["amount"])
        else:
            source.append(
                stripe_record(
                    transaction["source"], transaction["amount"], transaction["currency"]
                )
            )

    return {
        "ledger": ledger,
        "source": source,
        "awaiting": awaiting,
        "excluded": excluded,
    }
