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
