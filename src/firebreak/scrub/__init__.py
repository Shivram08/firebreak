"""PII redaction and length caps for telemetry text (hard rule 6).

Every log line, span attribute, or event message passes through `scrub()`
before any LLM sees it. Redaction is conservative on secrets and personal data
and leaves operational detail (service names, pod IPs, error codes, ids) intact.
Scrubbing does not detect prompt injection; agent prompts treat telemetry as
data, and the action catalog plus approval tokens are the real controls.
"""

from __future__ import annotations

import re

DEFAULT_MAX_LEN = 300
TRUNCATION_MARK = "…[+{n}]"

_CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_CREDS = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
_BEARER = re.compile(r"\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SECRET_KV = re.compile(
    r"""(?P<key>\b[\w.-]*(?:password|passwd|secret|token|api[_-]?key|apikey|authorization|cvv|cvc|pin)[\w.-]*)
        (?P<sep>["']?\s*[:=]\s*["']?)
        (?P<value>[^\s"',;&}]+)""",
    re.IGNORECASE | re.VERBOSE,
)
# 13-19 digits, optionally grouped by spaces or dashes; confirmed with Luhn below.
# Card numbers start with 2-6 (Mastercard, Visa, Amex, Discover); epoch
# timestamps in ms/us/ns start with 1 until 2033 and pass Luhn 1 time in 10.
_CARD = re.compile(r"(?<![\d-])[2-6](?:[ -]?\d){12,18}(?![\d-])")
# Separators are required between groups: bare digit runs are epoch millis, ids, amounts.
_PHONE = re.compile(
    r"(?<![\w-])(?:\+\d{1,3}[ .-])?(?:\(\d{3}\)\s?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])"
)


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _redact_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    # An ungrouped run needs 15+ digits: 13-14 digit runs are mostly ids and amounts.
    min_len = 13 if digits != raw else 15
    return "[card]" if min_len <= len(digits) <= 19 and _luhn_ok(digits) else raw


def redact(text: str) -> str:
    """Remove secrets and personal data; keeps length uncapped."""
    text = _URL_CREDS.sub(lambda m: f"{m.group('scheme')}[creds]@", text)
    text = _JWT.sub("[jwt]", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} [token]", text)
    text = _SECRET_KV.sub(lambda m: f"{m.group('key')}{m.group('sep')}[redacted]", text)
    text = _EMAIL.sub("[email]", text)
    text = _CARD.sub(_redact_card, text)
    return _PHONE.sub("[phone]", text)


def scrub(text: str, max_len: int = DEFAULT_MAX_LEN) -> str:
    """Strip control characters, redact PII and secrets, collapse whitespace, cap length."""
    cleaned = _WHITESPACE.sub(" ", _CONTROL.sub(" ", text)).strip()
    redacted = redact(cleaned)
    if len(redacted) <= max_len:
        return redacted
    overflow = len(redacted) - max_len
    mark = TRUNCATION_MARK.format(n=overflow)
    keep = max(0, max_len - len(mark))
    return redacted[:keep] + TRUNCATION_MARK.format(n=len(redacted) - keep)
