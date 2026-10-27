"""Elasticsearch access for the logs server: API key on `sandbox-logs-*` only.

The key is minted from the `sandbox-logs-reader` file-realm user (read on
`sandbox-logs-*`, nothing else) by `make servers`, so hard rules 2 and 7 hold at
the credential level: this client cannot read firebreak's own `firebreak-*`
indices or write anything.
"""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from firebreak.tools.common.errors import ErrorCode, fail
from firebreak.tools.common.retry import DEFAULT_TIMEOUT, with_retry

API_KEY_ENV = "FIREBREAK_ES_API_KEY"
CA_ENV = "FIREBREAK_ES_CA"
INDEX = "sandbox-logs-*"
SERVICE_FIELD = "resource.attributes.service.name"
BODY_FIELD = "body.text"

# OTel severity numbers, with severity_text fallbacks: SDKs disagree on the text
# (INFO/info/Information, WARN/Warning, error/Error) and some set only one field.
LEVELS: dict[str, tuple[int, int, tuple[str, ...]]] = {
    "debug": (5, 8, ("debug", "dbg", "trace")),
    "info": (9, 12, ("info", "information")),
    "warn": (13, 16, ("warn", "warning")),
    "error": (17, 24, ("error", "err", "fatal", "critical", "crit")),
}


@dataclass(frozen=True)
class LogLine:
    at: datetime
    body: str
    level: str | None


def level_filter(level: str) -> dict[str, Any]:
    lo, hi, names = LEVELS[level]
    should: list[dict[str, Any]] = [{"range": {"severity_number": {"gte": lo, "lte": hi}}}]
    should += [{"term": {"severity_text": {"value": n, "case_insensitive": True}}} for n in names]
    return {"bool": {"should": should, "minimum_should_match": 1}}


def _verify() -> ssl.SSLContext | bool:
    """Verify against ECK's CA; the host port is 127.0.0.1, which the cert doesn't name."""
    ca = os.environ.get(CA_ENV)
    if not ca:
        return True
    ctx = ssl.create_default_context(cafile=ca)
    ctx.check_hostname = False
    return ctx


class ElasticLogs:
    def __init__(self, base_url: str, api_key: str | None = None,
                 client: httpx.AsyncClient | None = None) -> None:  # fmt: skip
        key = api_key or os.environ.get(API_KEY_ENV)
        if not key and client is None:
            raise RuntimeError(f"{API_KEY_ENV} is not set; start servers via `make servers`")
        self._base = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            verify=_verify(),
            headers={"Authorization": f"ApiKey {key}"},
        )

    async def search(self, body: dict[str, Any]) -> dict[str, Any]:
        async def call() -> httpx.Response:
            resp = await self._client.post(f"{self._base}/{INDEX}/_search", json=body)
            if resp.status_code >= 500 or resp.status_code == 429:
                resp.raise_for_status()
            return resp

        resp = await with_retry(call)
        if resp.status_code in (401, 403):
            raise fail(
                ErrorCode.backend_error, "log store rejected the credentials", "restart servers"
            )
        if resp.status_code >= 400:
            raise fail(ErrorCode.backend_error, f"log store returned {resp.status_code}")
        result: dict[str, Any] = resp.json()
        return result

    async def lines(
        self,
        service: str,
        start: datetime,
        end: datetime,
        *,
        level: str | None = None,
        contains: str | None = None,
        size: int = 2000,
    ) -> tuple[int, list[LogLine]]:
        """(total matching lines, up to `size` most recent lines)."""
        filters: list[dict[str, Any]] = [
            {"term": {SERVICE_FIELD: service}},
            {"range": {"@timestamp": {"gte": start.isoformat(), "lt": end.isoformat()}}},
        ]
        if level:
            filters.append(level_filter(level))
        if contains:
            filters.append({"match_phrase": {BODY_FIELD: contains}})
        body = {
            "size": size,
            "track_total_hits": True,
            "query": {"bool": {"filter": filters}},
            "sort": [{"@timestamp": "desc"}],
            "_source": ["@timestamp", BODY_FIELD, "severity_text"],
        }
        result = await self.search(body)
        hits = result["hits"]
        lines = [_to_line(h["_source"]) for h in hits["hits"]]
        return int(hits["total"]["value"]), [ln for ln in lines if ln.body]


def _to_line(src: dict[str, Any]) -> LogLine:
    ts = src.get("@timestamp")
    at = _parse_ts(ts)
    body = (
        (src.get("body") or {}).get("text")
        if isinstance(src.get("body"), dict)
        else src.get(BODY_FIELD)
    )
    return LogLine(at=at, body=str(body or ""), level=src.get("severity_text"))


def _parse_ts(ts: Any) -> datetime:
    # otel mapping stores @timestamp as epoch millis (sometimes fractional) or ISO.
    if isinstance(ts, int | float) or (isinstance(ts, str) and ts.replace(".", "", 1).isdigit()):
        return datetime.fromtimestamp(float(ts) / 1000, tz=UTC)
    return datetime.fromisoformat(str(ts)).astimezone(UTC)
