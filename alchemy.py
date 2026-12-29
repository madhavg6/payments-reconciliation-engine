"""Fetch USDC Transfer logs and the latest block number from Alchemy."""

import json
import time

import requests

from config import USDC_CONTRACT, get_secret
from http_util import Retryable, fetch

URL = "https://eth-mainnet.g.alchemy.com/v2"
BLOCKS_PER_CALL = 10  # Free plan maximum, counting both ends
# keccak256("Transfer(address,address,uint256)")
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def send_rpc(method, params):
    return requests.post(
        URL,
        headers={"Authorization": f"Bearer {get_secret('ALCHEMY_KEY')}"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=60,
    )


def parse_rpc(text):
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        raise Retryable("response is not complete JSON") from None
    if body.get("error") or body.get("result") is None:
        error = body.get("error") or {}
        if error.get("code") == 429:
            raise Retryable(f"Alchemy: {error}")
        raise RuntimeError(f"Alchemy: {error or 'response has no result'}")
    return body["result"]


def parse_logs(text, start, end):
    """Return the logs in one response, or raise if any do not belong there."""
    logs = parse_rpc(text)
    if not isinstance(logs, list):
        raise RuntimeError("Alchemy eth_getLogs did not return a list")
    seen = set()
    for log in logs:
        block = int(log["blockNumber"], 16)
        position = (block, int(log["logIndex"], 16))
        if not start <= block <= end:
            raise RuntimeError(f"Alchemy returned block {block}, not {start}-{end}")
        if log["address"].lower() != USDC_CONTRACT.lower():
            raise RuntimeError(f"Alchemy block {block}: log for another contract")
        if log["topics"][0] != TRANSFER_TOPIC or len(log["topics"]) != 3:
            raise RuntimeError(f"Alchemy block {block}: not a Transfer log")
        if log["removed"]:
            raise RuntimeError(f"Alchemy block {block}: log removed by a reorg")
        if position in seen:
            raise RuntimeError(f"Alchemy returned log {position} twice")
        seen.add(position)
    return logs


def fetch_logs(start, end, send=send_rpc, sleep=time.sleep):
    query = {
        "fromBlock": hex(start),
        "toBlock": hex(end),
        "address": USDC_CONTRACT,
        "topics": [TRANSFER_TOPIC],
    }
    text, _ = fetch(
        lambda: send("eth_getLogs", [query]),
        lambda body: parse_logs(body, start, end),
        sleep,
    )
    return [text]


def latest_block():
    _, result = fetch(lambda: send_rpc("eth_blockNumber", []), parse_rpc)
    return int(result, 16)


def logs_from_chunk(chunk):
    return parse_logs(chunk["bodies"][0], chunk["start"], chunk["end"])
