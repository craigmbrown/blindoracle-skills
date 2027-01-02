"""pay.py must refuse before it signs. No network, no real key. Run: python3 -m pytest tests"""
import importlib.util
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("pay", ROOT / "pay-blindoracle-via-x402" / "pay.py")
pay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pay)
URL = "https://api.craigmbrown.com/v1/reputation/blindoracle"


def quote(**kw):
    return {"accepts": [{"scheme": "exact", "network": pay.NETWORK, "asset": pay.USDC, "amount": "10000",
                         "payTo": pay.PAY_TO, "extra": {"name": "USD Coin", "version": "2"}, **kw}]}


@pytest.mark.parametrize("url", [
    "http://api.craigmbrown.com/x", "https://evil.example/x", "https://api.craigmbrown.com.evil.example/x",
    "https://api.craigmbrown.com@evil.example/x", "https://u:p@api.craigmbrown.com/x",
    "https://api.craigmbrown.com:8443/x", "https://api.craigmbrown.com:bad/x", "file:///etc/passwd", ""])
def test_other_urls_are_refused(url):
    assert pay.check_url(url)


def test_our_url_is_allowed():
    assert pay.check_url(URL) == ""


@pytest.mark.parametrize("bad,why", [
    ({"payTo": "0x" + "1" * 40}, "not BlindOracle"), ({"amount": "1000001"}, "limit"),
    ({"amount": "-1"}, "not valid"), ({"amount": "0"}, "not valid"), ({"amount": "1e9"}, "not valid"),
    ({"amount": "²"}, "not valid"), ({"network": "eip155:1"}, "USDC on Base"),
    ({"asset": "0x" + "2" * 40}, "USDC on Base"), ({"scheme": "upto"}, "USDC on Base")])
def test_bad_quotes_are_refused(bad, why):
    assert why in pay.check_challenge(quote(**bad), Decimal("1"))


def test_good_quotes():
    assert pay.check_challenge(quote(), Decimal("1")) == ""
    assert pay.check_challenge(quote(amount="1000000"), Decimal("1")) == ""
    assert pay.check_challenge(quote(amount="5000000"), Decimal("5")) == ""
    assert pay.check_challenge({}, Decimal("1")) and pay.check_challenge({"accepts": []}, Decimal("1"))


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0", "abc"])
def test_bad_limits_are_rejected(value, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["pay.py", "--url", URL, "--max-usd", value])
    with pytest.raises(SystemExit):
        pay.main()


def test_main_never_signs_a_refused_quote(monkeypatch):
    pytest.importorskip("eth_account")
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr(pay, "fetch_challenge", lambda u: {"challenge": quote(amount="99000000")})
    monkeypatch.setattr(pay, "build_payment", lambda *a: pytest.fail("signed a refused quote"))
    monkeypatch.setattr(sys, "argv", ["pay.py", "--url", URL])
    assert pay.main() == 3


@pytest.mark.parametrize("http_error,code", [(False, 0), (True, 1)])
def test_main_signs_and_sends_a_good_quote(monkeypatch, http_error, code):
    pytest.importorskip("eth_account")
    import base64
    import io
    sent = []

    class Reply(io.BytesIO):
        status = 200

    def fake_open(req, timeout):
        sent.append(req)
        if http_error:
            raise pay.urllib.error.HTTPError(URL, 402, "no", {}, io.BytesIO(b"{}"))
        return Reply(b"{}")
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr(pay, "fetch_challenge", lambda u: {"challenge": quote()})
    monkeypatch.setattr(pay.OPENER, "open", fake_open)
    monkeypatch.setattr(sys, "argv", ["pay.py", "--url", URL])
    assert pay.main() == code
    body = json.loads(base64.b64decode(dict(sent[0].header_items())["X-payment"]))
    assert body["payload"]["authorization"]["to"] == pay.PAY_TO
    assert body["payload"]["authorization"]["value"] == "10000"


def test_redirects_are_not_followed():
    assert pay.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example") is None


def test_no_skill_asks_for_unrestricted_tools():
    lines = [(p, m) for p in ROOT.glob("**/SKILL.md")
             for m in re.findall(r"^allowed-tools:(.*)$", p.read_text(), re.M)]
    assert len(lines) >= 8
    for path, line in lines:
        assert not re.search(r"\b(Bash|WebFetch)\b(?!\()", line), path
        assert not re.search(r"Bash\(curl[^)]*\*", line), f"{path}: a wildcard lets extra curl arguments through"
