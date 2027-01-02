#!/usr/bin/env python3
# Copyright (c) 2026 Craig M. Brown. All rights reserved.
"""pay-blindoracle-via-x402 — public buyer skill for BlindOracle SKUs.

Self-contained x402 v2 "exact" buyer: signs an EIP-3009 TransferWithAuthorization
for USDC on Base and submits it as the X-PAYMENT header to a BlindOracle x402
endpoint. Gasless (the CDP facilitator submits the tx); self-custodial (you sign,
you never share the key). A valid signature lets the payee collect the signed amount,
so nothing is signed until check_challenge() passes:
  - the URL is https://api.craigmbrown.com
  - the payment is USDC on Base, to BlindOracle's published address
  - the amount is at or under --max-usd (default $1.00 per call)
The limit is per call. It does not add up spending across calls.

Usage:
  # print the HTTP 402 challenge only — no key needed, nothing is sent
  python3 pay.py --url https://api.craigmbrown.com/v1/reputation/blindoracle --dry-run

  # sign + submit + settle on Base, return the deliverable + tx (BUYER_PRIVATE_KEY already set)
  python3 pay.py --url https://api.craigmbrown.com/v1/reputation/blindoracle --max-usd 0.05

Requires: pip install eth-account
Wallet key is read from the BUYER_PRIVATE_KEY environment variable ONLY.
Never hardcode a private key in this file or pass it on the command line.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

UA = "Mozilla/5.0 (pay-blindoracle-via-x402 skill)"
ALLOWED_HOST = "api.craigmbrown.com"
PAY_TO = "0x5E709929A4AB69eC3a8811d03417869059BC4EB9"  # BlindOracle's published payment address
NETWORK = "eip155:8453"  # Base mainnet
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
DEFAULT_MAX_USD = "1.00"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could carry the request, or the signed payment, to another site."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def check_url(url: str) -> str:
    """Return why this URL is refused, or "" when it is BlindOracle's own API over https."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "the URL is not valid"
    if parts.scheme != "https" or parts.hostname != ALLOWED_HOST or port not in (None, 443):
        return f"only https://{ALLOWED_HOST} is allowed"
    if parts.username or parts.password:
        return "the URL must not contain a login"
    return ""


def parse_usd(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("must be a dollar amount, for example 0.25")
    if not value.is_finite() or value <= 0:
        raise argparse.ArgumentTypeError("must be above zero")
    return value


def check_challenge(challenge: dict, max_usd: Decimal, pay_to: str = PAY_TO) -> str:
    """Return why this quote must not be signed, or "" when it is safe to sign."""
    try:
        quote = challenge["accepts"][0]
        scheme, network = quote["scheme"], quote["network"]
        asset, payee = str(quote["asset"]).lower(), str(quote["payTo"]).lower()
        raw = str(quote["amount"])
    except (KeyError, IndexError, TypeError):
        return "the price quote is incomplete"
    if scheme != "exact" or network != NETWORK or asset != USDC.lower():
        return "the quote is not for USDC on Base"
    if payee != pay_to.lower():
        return f"the quote pays {quote['payTo']}, not BlindOracle's address {pay_to}"
    if not (raw.isascii() and raw.isdigit()) or int(raw) == 0:
        return f"the quoted amount {raw!r} is not valid"
    price = Decimal(int(raw)) / 1_000_000
    if price > max_usd:
        return f"the price is ${price} and the limit is ${max_usd}; rerun with --max-usd {price} to accept it"
    return ""


def fetch_challenge(url: str) -> dict:
    """GET the endpoint; return the x402 402-challenge JSON (or raise)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with OPENER.open(req, timeout=15) as r:
            return {
                "status": r.status,
                "note": "endpoint returned non-402 (no payment required?)",
                "body": r.read(2000).decode("utf-8", "replace"),
            }
    except urllib.error.HTTPError as e:
        if e.code == 402:
            try:
                return {"status": 402, "challenge": json.loads(e.read())}
            except Exception:
                return {"status": 402, "challenge_raw": "unparseable 402 body"}
        return {"status": e.code, "error": e.reason}


def build_payment(acct, challenge: dict) -> dict:
    """Sign an EIP-3009 TransferWithAuthorization for the quoted USDC amount."""
    from eth_account.messages import encode_typed_data

    accepts = challenge["accepts"][0]
    chain_id = int(accepts["network"].split(":")[1])  # eip155:8453 -> 8453
    usdc = accepts["asset"]
    now = int(time.time())
    auth = {
        "from": acct.address,
        "to": accepts["payTo"],
        "value": int(accepts["amount"]),
        "validAfter": 0,
        # generous window so the facilitator has time to submit
        "validBefore": now + max(int(accepts.get("maxTimeoutSeconds", 60)), 300),
        "nonce": "0x" + secrets.token_bytes(32).hex(),
    }
    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"},
                {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"},
                {"name": "nonce", "type": "bytes32"},
            ],
        },
        "domain": {
            "name": accepts["extra"]["name"],
            "version": accepts["extra"]["version"],
            "chainId": chain_id,
            "verifyingContract": usdc,
        },
        "primaryType": "TransferWithAuthorization",
        "message": auth,
    }
    signed = acct.sign_message(encode_typed_data(full_message=typed))
    sig = signed.signature.hex()
    if not sig.startswith("0x"):
        sig = "0x" + sig
    # canonical x402 v2 PaymentPayload: {x402Version, payload, accepted, resource, extensions}
    accepted = {
        k: accepts[k]
        for k in ("scheme", "network", "asset", "amount", "payTo", "maxTimeoutSeconds", "extra")
        if k in accepts
    }
    extensions = accepts.get("extensions") or challenge.get("extensions")
    payment = {
        "x402Version": 2,
        "payload": {
            "signature": sig,
            "authorization": {
                "from": auth["from"],
                "to": auth["to"],
                "value": str(auth["value"]),
                "validAfter": str(auth["validAfter"]),
                "validBefore": str(auth["validBefore"]),
                "nonce": auth["nonce"],
            },
        },
        "accepted": accepted,
    }
    if challenge.get("resource"):
        payment["resource"] = challenge["resource"]
    if extensions:
        payment["extensions"] = extensions
    return payment


def print_challenge(url: str) -> int:
    """--dry-run: show the 402 challenge and exit without paying."""
    print(json.dumps(fetch_challenge(url), indent=2)[:4000])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Pay a BlindOracle SKU via x402.")
    ap.add_argument("--url", required=True, help="BlindOracle x402 endpoint")
    ap.add_argument("--dry-run", action="store_true", help="fetch + print the 402 challenge only")
    ap.add_argument("--max-usd", type=parse_usd, default=parse_usd(DEFAULT_MAX_USD),
                    help=f"refuse to pay more than this for one call (default {DEFAULT_MAX_USD})")
    ap.add_argument("--pay-to", default=PAY_TO,
                    help="expected payment address; change only if BlindOracle publishes a new one")
    args = ap.parse_args()

    refused = check_url(args.url)
    if refused:
        print(f"ERROR: {refused}", file=sys.stderr)
        return 2

    if args.dry_run:
        return print_challenge(args.url)

    key = os.environ.get("BUYER_PRIVATE_KEY")
    if not key:
        print("ERROR: set BUYER_PRIVATE_KEY (never hardcode a key in this file).", file=sys.stderr)
        return 2

    try:
        from eth_account import Account
    except ImportError:
        print("ERROR: pip install eth-account", file=sys.stderr)
        return 2

    acct = Account.from_key(key)
    challenge_resp = fetch_challenge(args.url)
    challenge = challenge_resp.get("challenge")
    if not challenge:
        print(f"ERROR: endpoint did not return a 402 challenge: {challenge_resp}", file=sys.stderr)
        return 2
    refused = check_challenge(challenge, args.max_usd, args.pay_to)
    if refused:
        print(f"REFUSED, nothing signed: {refused}", file=sys.stderr)
        return 3

    a = challenge["accepts"][0]
    print(f"[pay] {args.url}")
    print(
        f"[pay] from={acct.address} -> payTo={a['payTo']} "
        f"amount={int(a['amount']) / 1e6:.4f} USDC net={a['network']}"
    )
    payload = build_payment(acct, challenge)
    header = base64.b64encode(json.dumps(payload).encode()).decode()
    print(f"[pay] X-PAYMENT built ({len(header)} b64 chars)")

    req = urllib.request.Request(
        args.url, headers={"User-Agent": UA, "X-PAYMENT": header, "X-402-Payment": header}
    )
    try:
        resp = OPENER.open(req, timeout=120)
        status = resp.status
        body = resp.read().decode()
        print(f"[pay] HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        status = e.code
        body = e.read().decode()
        print(f"[pay] HTTP {e.code}")
    print("[pay] response:", body[:1200])
    return 0 if status < 300 else 1


if __name__ == "__main__":
    raise SystemExit(main())
