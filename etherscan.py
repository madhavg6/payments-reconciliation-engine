"""Fetch USDC transfers from Etherscan V2 tokentx, one block at a time.

tokentx has no log index, so a row repeated across pages would look like a real
identical transfer. One block almost always fits on one page, which avoids that.
"""

import json
import time

import requests

from config import USDC_CONTRACT, get_secret
from http_util import Retryable, fetch

URL = "https://api.etherscan.io/v2/api"
PAGE_SIZE = 1000  # Free plan maximum. Larger requests are silently cut to this.
MAX_PAGES = 10  # Etherscan rejects page * offset > 10,000
SECONDS_BETWEEN_CALLS = 0.4  # Free plan allows 3 calls per second
TEMPORARY = ("rate limit", "timeout", "too busy")


def send_page(block, page):
    time.sleep(SECONDS_BETWEEN_CALLS)
    return requests.get(
        URL,
        params={
            "chainid": 1,
            "module": "account",
            "action": "tokentx",
            "contractaddress": USDC_CONTRACT,
            "startblock": block,
            "endblock": block,
            "page": page,
            "offset": PAGE_SIZE,
            "sort": "asc",
            "apikey": get_secret("ETHERSCAN_KEY"),
        },
        timeout=60,
    )


def parse_page(text, block):
    """Return the rows in one response, or raise. Never turns an error into []."""
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        raise Retryable("response is not complete JSON") from None
    status, message, rows = body.get("status"), body.get("message"), body.get("result")

    # Errors also use status "0", so only this exact response means "empty".
    if status == "0" and message == "No transactions found" and rows == []:
        return []
    if status != "1" or message != "OK" or not isinstance(rows, list) or not rows:
        reason = f"Etherscan block {block}: {message}: {str(rows)[:200]}"
        if any(word in reason.lower() for word in TEMPORARY):
            raise Retryable(reason)
        raise RuntimeError(reason)

    if len(rows) > PAGE_SIZE:
        raise RuntimeError(f"Etherscan block {block}: {len(rows)} rows on one page")
    for row in rows:
        if int(row["blockNumber"]) != block:
            raise RuntimeError(f"Etherscan returned a row outside block {block}")
        if row["contractAddress"].lower() != USDC_CONTRACT.lower():
            raise RuntimeError(f"Etherscan block {block}: row for another token")
    return rows


def fetch_block(block, _end=None, send=send_page, sleep=time.sleep):
    """Return the raw body of every page for one block."""
    bodies = []
    for page in range(1, MAX_PAGES + 1):
        text, rows = fetch(
            lambda: send(block, page), lambda body: parse_page(body, block), sleep
        )
        bodies.append(text)
        # A full page may be cut off, so only a short page ends the block.
        if len(rows) < PAGE_SIZE:
            return bodies
    raise RuntimeError(f"Etherscan block {block} fills the 10,000 row window")


def rows_from_chunk(chunk):
    return [
        row for body in chunk["bodies"] for row in parse_page(body, chunk["start"])
    ]
