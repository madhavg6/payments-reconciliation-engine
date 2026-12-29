"""Load keys from .env, refuse non-sandbox Stripe keys, and redact secrets."""

import os
from pathlib import Path

from dotenv import load_dotenv

SECRET_NAMES = ("STRIPE_KEY", "ETHERSCAN_KEY", "ALCHEMY_KEY", "DATABASE_URL")
USDC_CONTRACT = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"

# utf-8-sig also accepts files saved with a byte order mark, common on Windows.
load_dotenv(Path(__file__).with_name(".env"), encoding="utf-8-sig")


def get_secret(name):
    """Return one secret, or exit naming the variable but never its value."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is missing from .env")
    if name == "STRIPE_KEY" and not value.startswith("sk_test_"):
        raise SystemExit("STRIPE_KEY must start with sk_test_. Refusing to run.")
    return value


def redact(text):
    """Replace any secret in text. Use on everything built from an exception."""
    text = str(text)
    for name in SECRET_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            text = text.replace(value, f"<{name}>")
    return text
