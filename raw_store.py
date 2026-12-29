"""Append-only JSONL storage for raw API responses.

Each line is one finished chunk: {"start", "end", "bodies"}. "bodies" holds the
exact response text of each page. A chunk is saved only when it is complete.
"""

import json
import os


def load_chunks(path):
    """Return saved chunks in block order, dropping a half-written last line."""
    if not path.exists():
        return []
    data = path.read_bytes()
    complete = data[: data.rfind(b"\n") + 1]
    if len(complete) < len(data):
        print(f"  {path.name}: dropping a half-written last line")
        with open(path, "r+b") as file:
            file.truncate(len(complete))
    chunks = [json.loads(line) for line in complete.splitlines()]
    starts = [chunk["start"] for chunk in chunks]
    if len(starts) != len(set(starts)):
        raise RuntimeError(f"{path} contains the same chunk twice")
    return sorted(chunks, key=lambda chunk: chunk["start"])


def append_chunk(path, start, end, bodies):
    line = json.dumps({"start": start, "end": end, "bodies": bodies}) + "\n"
    with open(path, "ab") as file:
        file.write(line.encode())
        file.flush()
        os.fsync(file.fileno())


def ingest_chunks(path, ranges, fetch_bodies):
    """Fetch and save every (start, end) not saved yet. Return how many were new."""
    done = {(chunk["start"], chunk["end"]) for chunk in load_chunks(path)}
    if not done <= set(ranges):
        raise RuntimeError(f"{path} has chunks outside the requested block range")
    todo = [r for r in ranges if r not in done]
    for start, end in todo:
        append_chunk(path, start, end, fetch_bodies(start, end))
    return len(todo)
