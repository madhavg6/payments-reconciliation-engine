"""Load keys from .env, refuse non-sandbox Stripe keys, and redact secrets."""

import os
from pathlib import Path

from dotenv import load_dotenv
from psycopg.conninfo import conninfo_to_dict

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


def secret_values():
    """Return {label: value} for everything that must never be shown."""
    values = {name: os.environ.get(name, "").strip() for name in SECRET_NAMES}
    # Postgres errors can name the host without quoting the whole URL.
    try:
        parts = conninfo_to_dict(values["DATABASE_URL"])
    except Exception:
        parts = {}
    host = parts.get("host") or ""
    values["DATABASE_PASSWORD"] = parts.get("password") or ""
    values["DATABASE_HOST"] = host
    values["DATABASE_ENDPOINT"] = host.split(".")[0].removesuffix("-pooler")
    return {label: value for label, value in values.items() if value}


def redact(text):
    """Replace any secret in text. Use on everything built from an exception."""
    text = str(text)
    # Longest first, so a whole URL is replaced before the parts inside it.
    for label, value in sorted(secret_values().items(), key=lambda x: -len(x[1])):
        text = text.replace(value, f"<{label}>")
    return text
