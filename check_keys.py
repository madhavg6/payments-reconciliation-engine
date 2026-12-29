"""Small read-only live calls that confirm each API key works."""

import requests
import stripe

from config import USDC_CONTRACT, get_secret, redact

ALCHEMY_URL = "https://eth-mainnet.g.alchemy.com/v2"
ETHERSCAN_URL = "https://api.etherscan.io/v2/api"


def alchemy_call(key, method):
    # The key goes in a header, so it never appears in a URL.
    response = requests.post(
        ALCHEMY_URL,
        headers={"Authorization": f"Bearer {key}"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": []},
        timeout=30,
    )
    response.raise_for_status()
    body = response.json()
    if "result" not in body:
        raise RuntimeError(f"Alchemy {method} failed: {body.get('error')}")
    return body["result"]


def check_alchemy():
    chain_id = int(alchemy_call(get_secret("ALCHEMY_KEY"), "eth_chainId"), 16)
    if chain_id != 1:
        raise RuntimeError(f"Alchemy is on chain {chain_id}, expected 1")
    latest = int(alchemy_call(get_secret("ALCHEMY_KEY"), "eth_blockNumber"), 16)
    print(f"Alchemy:   OK, chain id {chain_id}, latest block {latest}")
    return latest


def check_etherscan(block):
    response = requests.get(
        ETHERSCAN_URL,
        params={
            "chainid": 1,
            "module": "account",
            "action": "tokentx",
            "contractaddress": USDC_CONTRACT,
            "startblock": block,
            "endblock": block,
            "page": 1,
            "offset": 1,
            "sort": "asc",
            "apikey": get_secret("ETHERSCAN_KEY"),
        },
        timeout=30,
    )
    response.raise_for_status()
    body = response.json()
    # Etherscan reports errors with HTTP 200, so the status field must be checked.
    if body.get("status") != "1":
        raise RuntimeError(f"Etherscan: {body.get('message')}: {body.get('result')}")
    row = body["result"][0]
    if int(row["blockNumber"]) != block:
        raise RuntimeError(f"Etherscan returned block {row['blockNumber']}, not {block}")
    print(f"Etherscan: OK, {len(body['result'])} {row['tokenSymbol']} row from block {block}")
    print(f"           fields: {', '.join(sorted(row))}")


def check_stripe():
    client = stripe.StripeClient(get_secret("STRIPE_KEY"))
    account = client.v1.accounts.retrieve_current()
    print(
        f"Stripe:    OK, country {account.country}, "
        f"default currency {account.default_currency}"
    )
    if account.default_currency != "usd":
        raise RuntimeError("Stripe default currency is not USD. Stopping.")

    balance = client.v1.balance.retrieve()
    if balance.livemode:
        raise RuntimeError("Stripe returned live-mode data. Stopping.")
    print(f"           balance currencies: {sorted({b.currency for b in balance.pending})}")

    for name in ("charges", "refunds", "balance_transactions"):
        page = getattr(client.v1, name).list(params={"limit": 1})
        print(f"           {name}: {'NOT EMPTY' if page.data else 'empty'}")


def main():
    # Validate every key before making any network call.
    for name in ("STRIPE_KEY", "ETHERSCAN_KEY", "ALCHEMY_KEY"):
        get_secret(name)
    try:
        latest = check_alchemy()
        check_etherscan(latest - 100)
        check_stripe()
    except Exception as error:
        # "from None" drops the traceback, which can contain a URL with a key.
        raise SystemExit(redact(f"FAILED: {type(error).__name__}: {error}")) from None


if __name__ == "__main__":
    main()
