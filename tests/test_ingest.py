"""Ingest tests. Fake responses only, no network."""

import json
from types import SimpleNamespace

import pytest
import requests

import alchemy
import etherscan
from config import USDC_CONTRACT
from http_util import MAX_ATTEMPTS
from raw_store import append_chunk, ingest_chunks, load_chunks

BLOCK = 500


def response(body, status=200):
    text = body if isinstance(body, str) else json.dumps(body)
    return SimpleNamespace(status_code=status, text=text, headers={})


def page(count, block=BLOCK):
    row = {"blockNumber": str(block), "contractAddress": USDC_CONTRACT.lower()}
    return response({"status": "1", "message": "OK", "result": [row] * count})


EMPTY = response({"status": "0", "message": "No transactions found", "result": []})


def replay(*items):
    """A fake send() that returns or raises each item in turn, counting calls."""
    queue = list(items)

    def send(*_args):
        send.calls += 1
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    send.calls = 0
    return send


def fetch_block(send):
    return etherscan.fetch_block(BLOCK, send=send, sleep=lambda _: None)


def log(block=BLOCK, index=0, **changes):
    return {
        "address": USDC_CONTRACT.lower(),
        "blockNumber": hex(block),
        "logIndex": hex(index),
        "removed": False,
        "topics": [alchemy.TRANSFER_TOPIC, "0x0", "0x0"],
    } | changes


def logs_text(*logs):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": list(logs)})


# Pagination and truncation


def test_short_page_ends_the_block():
    send = replay(page(3))
    assert len(fetch_block(send)) == 1


def test_full_page_is_followed_by_the_next_page():
    bodies = fetch_block(replay(page(1000), page(5)))
    chunk = {"start": BLOCK, "end": BLOCK, "bodies": bodies}
    assert len(etherscan.rows_from_chunk(chunk)) == 1005


def test_exactly_one_full_page_needs_an_empty_second_page():
    assert len(fetch_block(replay(page(1000), EMPTY))) == 2


def test_block_that_fills_the_window_fails():
    with pytest.raises(RuntimeError, match="10,000 row window"):
        fetch_block(replay(*[page(1000)] * 10))


def test_cut_off_json_is_retried():
    send = replay(response('{"status":"1","mess'), page(1))
    fetch_block(send)
    assert send.calls == 2


# Errors must never look like "no results"


def test_only_the_exact_message_means_empty():
    assert etherscan.parse_page(EMPTY.text, BLOCK) == []


@pytest.mark.parametrize(
    "body",
    [
        {"status": "0", "message": "NOTOK", "result": "Invalid API Key"},
        {"status": "0", "message": "Result window is too large", "result": None},
        {"status": "0", "message": "NOTOK", "result": []},
        {"status": "1", "message": "OK", "result": []},
    ],
)
def test_etherscan_errors_fail_without_retry(body):
    send = replay(response(body))
    with pytest.raises(RuntimeError):
        fetch_block(send)
    assert send.calls == 1


def test_etherscan_row_from_another_block_fails():
    with pytest.raises(RuntimeError, match="outside block"):
        fetch_block(replay(page(1, block=BLOCK + 1)))


@pytest.mark.parametrize(
    "body",
    [
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "range"}},
        {"jsonrpc": "2.0", "id": 1, "result": None},
        {"jsonrpc": "2.0", "id": 1},
    ],
)
def test_alchemy_errors_fail(body):
    with pytest.raises(RuntimeError):
        alchemy.parse_logs(json.dumps(body), BLOCK, BLOCK)


@pytest.mark.parametrize(
    "logs",
    [
        [log(block=BLOCK + 1)],
        [log(index=7), log(index=7)],
        [log(removed=True)],
        [log(address="0xother")],
    ],
)
def test_alchemy_logs_that_do_not_belong_fail(logs):
    with pytest.raises(RuntimeError):
        alchemy.parse_logs(logs_text(*logs), BLOCK, BLOCK)


def test_alchemy_empty_result_is_valid():
    assert alchemy.parse_logs(logs_text(), BLOCK, BLOCK) == []


# Retries


@pytest.mark.parametrize(
    "failure",
    [
        response("slow down", status=429),
        response("oops", status=503),
        response({"status": "0", "message": "NOTOK", "result": "Max rate limit reached"}),
        requests.ConnectionError("dropped"),
        requests.Timeout("slow"),
    ],
)
def test_temporary_failures_are_retried(failure):
    send = replay(failure, page(2))
    assert len(fetch_block(send)) == 1
    assert send.calls == 2


def test_retries_give_up_loudly():
    send = replay(*[response("oops", status=500)] * MAX_ATTEMPTS)
    with pytest.raises(RuntimeError, match="Gave up"):
        fetch_block(send)


def test_errors_do_not_contain_the_key(monkeypatch, capsys):
    monkeypatch.setenv("ETHERSCAN_KEY", "SECRET123")
    error = requests.ConnectionError("failed url: /api?apikey=SECRET123")
    with pytest.raises(RuntimeError) as caught:
        fetch_block(replay(*[error] * MAX_ATTEMPTS))
    assert "SECRET123" not in str(caught.value) + capsys.readouterr().out


# Re-runs and resuming


def test_second_run_changes_nothing(tmp_path):
    path = tmp_path / "raw.jsonl"
    ranges = [(1, 1), (2, 2)]
    assert ingest_chunks(path, ranges, lambda start, end: ["body"]) == 2
    before = path.read_bytes()
    assert ingest_chunks(path, ranges, lambda start, end: ["other"]) == 0
    assert path.read_bytes() == before


def test_interrupted_run_fetches_only_what_is_missing(tmp_path):
    path = tmp_path / "raw.jsonl"
    fetched = []

    def stops_at_three(start, end):
        if start == 3:
            raise RuntimeError("interrupted")
        return ["body"]

    ranges = [(1, 1), (2, 2), (3, 3), (4, 4)]
    with pytest.raises(RuntimeError):
        ingest_chunks(path, ranges, stops_at_three)
    ingest_chunks(path, ranges, lambda start, end: fetched.append(start) or ["body"])
    assert fetched == [3, 4]


def test_half_written_last_line_is_dropped(tmp_path):
    path = tmp_path / "raw.jsonl"
    append_chunk(path, 1, 1, ["body"])
    with open(path, "ab") as file:
        file.write(b'{"start": 2, "en')
    assert [chunk["start"] for chunk in load_chunks(path)] == [1]
    append_chunk(path, 2, 2, ["body"])
    assert [chunk["start"] for chunk in load_chunks(path)] == [1, 2]


def test_raw_body_is_saved_unchanged(tmp_path):
    path = tmp_path / "raw.jsonl"
    body = '{ "odd":  "spacing\\n",\r\n "é": 1.10 }'
    append_chunk(path, 1, 1, [body])
    assert load_chunks(path)[0]["bodies"] == [body]
