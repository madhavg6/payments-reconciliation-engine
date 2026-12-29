"""One HTTP helper: retry temporary failures with backoff, fail on the rest."""

import random
import time

import requests

from config import redact

MAX_ATTEMPTS = 6


class Retryable(Exception):
    """Raised by a parser when a response body reports a temporary error."""


def fetch(send, parse, sleep=time.sleep):
    """Call send() until parse(body text) succeeds. Return (raw text, parsed).

    send makes one request. parse validates the body: it raises Retryable for
    temporary errors and anything else for permanent ones.
    """
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait = min(2 ** (attempt - 1), 30) + random.random()
        try:
            response = send()
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = max(wait, min(int(retry_after), 60))
                raise Retryable(f"HTTP {response.status_code}")
            if response.status_code != 200:
                raise RuntimeError(
                    redact(f"HTTP {response.status_code}: {response.text[:300]}")
                )
            return response.text, parse(response.text)
        except (
            Retryable,
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ) as error:
            # Network errors can contain the URL, and so the Etherscan key.
            reason = redact(f"{type(error).__name__}: {error}")
        if attempt < MAX_ATTEMPTS:
            print(f"  retry {attempt}/{MAX_ATTEMPTS - 1} in {wait:.1f}s: {reason}")
            sleep(wait)
    raise RuntimeError(f"Gave up after {MAX_ATTEMPTS} attempts: {reason}")
