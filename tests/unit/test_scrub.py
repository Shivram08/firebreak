import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from firebreak.scrub import redact, scrub

pytestmark = pytest.mark.unit

VISA = "4111 1111 1111 1111"  # Luhn-valid test number
VISA_DASHED = "4111-1111-1111-1111"


@pytest.mark.parametrize(
    ("raw", "must_not_contain", "must_contain"),
    [
        ("user jane.doe@example.com placed order", "jane.doe@example.com", "[email]"),
        (f"charge card {VISA} ok", "4111 1111", "[card]"),
        (f"card={VISA_DASHED}", "4111-1111", "[card]"),
        ('{"cvv": "123", "amount": 10}', '"123"', "[redacted]"),
        ("password=hunter2 user=bob", "hunter2", "user=bob"),
        ("Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop", "[token]"),
        ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijk", "eyJhbGci", "[jwt]"),
        ("dial postgres://admin:s3cret@db:5432/x", "s3cret", "[creds]@db"),
        ("call +1 415-555-0100 now", "555-0100", "[phone]"),
    ],
)
def test_redacts_known_pii(raw: str, must_not_contain: str, must_contain: str) -> None:
    out = scrub(raw)
    assert must_not_contain not in out
    assert must_contain in out


@pytest.mark.parametrize(
    "operational",
    [
        "GET /api/products/OLJCESPC7Z 200 in 12ms",
        "pod 10.244.0.17 connection refused on :8080",
        "orderId 97170af6-d1b8-11f1-a638-baab1371af53 shipped",
        "trace_id=cbd733e938a008bc20cc76aea417ed72 span_id=dec41f",
        "rpc error: code = Unavailable desc = connection error",
        "1793072557050 epoch millis",
        "1793072557050123 epoch micros",
        "1793072557050123456 epoch nanos",
        "order total 1234567890123 cents",  # 13 digits, fails Luhn: not a card
    ],
)
def test_keeps_operational_detail(operational: str) -> None:
    assert scrub(operational) == operational


def test_strips_control_and_ansi() -> None:
    assert scrub("\x1b[31mERROR\x1b[0m\tdisk\x00full\n\nretry") == "ERROR disk full retry"


def test_truncates_with_marker() -> None:
    out = scrub("x" * 1000, max_len=50)
    assert len(out) <= 50
    assert out.startswith("x")
    assert out.endswith("]")
    assert "…[+" in out


@settings(max_examples=300)
@given(st.text(max_size=2000), st.integers(min_value=20, max_value=500))
def test_output_is_bounded(text: str, max_len: int) -> None:
    assert len(scrub(text, max_len=max_len)) <= max_len


@settings(max_examples=300)
@given(st.text(max_size=500))
def test_scrub_is_idempotent(text: str) -> None:
    once = scrub(text, max_len=10_000)
    assert scrub(once, max_len=10_000) == once


_local = st.from_regex(r"[a-z][a-z0-9._]{0,15}", fullmatch=True)
_domain = st.from_regex(r"[a-z]{2,10}\.(com|org|io|net)", fullmatch=True)


@settings(max_examples=200)
@given(st.text(max_size=80), _local, _domain, st.text(max_size=80))
def test_no_email_survives_in_any_context(
    prefix: str, local: str, domain: str, suffix: str
) -> None:
    out = scrub(f"{prefix} {local}@{domain} {suffix}", max_len=10_000)
    assert f"{local}@{domain}" not in out


def _luhn_complete(body: str) -> str:
    digits = [int(c) for c in body]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return body + str((10 - total % 10) % 10)


@settings(max_examples=200)
@given(st.from_regex(r"[3-6][0-9]{14}", fullmatch=True), st.sampled_from([" ", "-", ""]))
def test_no_luhn_card_survives(body: str, sep: str) -> None:
    number = _luhn_complete(body)
    grouped = sep.join(number[i : i + 4] for i in range(0, 16, 4))
    out = scrub(f"paid with {grouped} today", max_len=10_000)
    assert re.sub(r"\D", "", grouped) not in re.sub(r"\D", "", out)


def test_redact_does_not_cap_length() -> None:
    assert len(redact("a" * 5000)) == 5000
