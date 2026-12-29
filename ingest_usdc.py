"""Ingest USDC transfers for one saved block range from both sources.

Usage: python ingest_usdc.py --blocks 10
"""

import argparse
import json
import os
from collections import Counter
from pathlib import Path

import alchemy
import etherscan
from config import redact
from raw_store import ingest_chunks, load_chunks

DATA = Path(__file__).with_name("data")
MIN_BLOCK_AGE = 100


def load_or_create_range(folder, blocks):
    """Choose the block range once. Later runs reuse the saved one."""
    path = folder / "range.json"
    if not path.exists():
        end = alchemy.latest_block() - MIN_BLOCK_AGE
        folder.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"start": end - blocks + 1, "end": end}))
        os.replace(temp, path)
    saved = json.loads(path.read_text())
    if saved["end"] - saved["start"] + 1 != blocks:
        raise RuntimeError(f"{path} does not hold {blocks} blocks")
    return saved["start"], saved["end"]


def print_table(folder, start, end):
    etherscan_rows = Counter(
        int(row["blockNumber"])
        for chunk in load_chunks(folder / "etherscan.jsonl")
        for row in etherscan.rows_from_chunk(chunk)
    )
    alchemy_logs = Counter(
        int(log["blockNumber"], 16)
        for chunk in load_chunks(folder / "alchemy.jsonl")
        for log in alchemy.logs_from_chunk(chunk)
    )
    print(f"\n{'block':>10} {'etherscan':>10} {'alchemy':>10} {'difference':>11}")
    for block in range(start, end + 1):
        left, right = etherscan_rows[block], alchemy_logs[block]
        print(f"{block:>10} {left:>10} {right:>10} {left - right:>11}")
    left, right = etherscan_rows.total(), alchemy_logs.total()
    print(f"{'total':>10} {left:>10} {right:>10} {left - right:>11}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--blocks", type=int, choices=(10, 100), default=10)
    blocks = parser.parse_args().blocks
    folder = DATA / f"blocks_{blocks}"

    start, end = load_or_create_range(folder, blocks)
    print(f"Blocks {start} to {end}")

    one_block = [(block, block) for block in range(start, end + 1)]
    ten_blocks = [
        (first, min(first + alchemy.BLOCKS_PER_CALL - 1, end))
        for first in range(start, end + 1, alchemy.BLOCKS_PER_CALL)
    ]
    new = ingest_chunks(folder / "etherscan.jsonl", one_block, etherscan.fetch_block)
    print(f"Etherscan: {new} new chunks, {len(one_block) - new} already saved")
    new = ingest_chunks(folder / "alchemy.jsonl", ten_blocks, alchemy.fetch_logs)
    print(f"Alchemy:   {new} new chunks, {len(ten_blocks) - new} already saved")
    print_table(folder, start, end)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(redact(f"FAILED: {type(error).__name__}: {error}")) from None
