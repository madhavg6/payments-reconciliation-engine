"""Both sources must produce the same normalized records."""

import json
from pathlib import Path

import pytest

from normalize import address_from_topic, from_alchemy, from_etherscan

# One real transaction from block 26732737, with only the fields we use.
DOUBLE = json.loads(
    (Path(__file__).parent / "fixtures" / "double_transfer.json").read_text()
)


def test_real_double_transfer_is_the_same_from_both_sources():
    etherscan, alchemy = from_etherscan(DOUBLE["etherscan"]), from_alchemy(DOUBLE["alchemy"])
    assert etherscan == alchemy
    assert [record["amount"] for record in etherscan] == [112375315421] * 2


def test_hash_and_addresses_are_lowercased():
    row = {"hash": "0xAB", "from": "0xCD", "to": "0xEF", "value": "1"}
    assert from_etherscan([row])[0]["group"] == ("0xab", "0xcd", "0xef")


def test_largest_uint256_stays_exact():
    biggest = 2**256 - 1
    row = {"hash": "0x1", "from": "0x2", "to": "0x3", "value": str(biggest)}
    log = DOUBLE["alchemy"][0] | {"data": hex(biggest)}
    assert from_etherscan([row])[0]["amount"] == biggest
    assert from_alchemy([log])[0]["amount"] == biggest


@pytest.mark.parametrize("topic", ["0x1234", "0x" + "f" * 64])
def test_topic_that_is_not_an_address_fails(topic):
    with pytest.raises(ValueError):
        address_from_topic(topic)
