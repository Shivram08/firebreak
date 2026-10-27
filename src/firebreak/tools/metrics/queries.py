"""RED PromQL definitions, shared by the metrics server and pipelines/export_metrics.

Dependency-free on purpose: the pipeline container imports it without the
server stack, and one definition keeps baselines and detect_anomalies aligned.
"""

from __future__ import annotations

CALLS = "traces_span_metrics_calls_total"
BUCKETS = "traces_span_metrics_duration_milliseconds_bucket"


def red_queries(service: str, namespace: str) -> dict[str, str]:
    sel = f'service_name="{service}",span_kind="SPAN_KIND_SERVER",k8s_namespace_name="{namespace}"'
    total = f"sum(rate({CALLS}{{{sel}}}[2m]))"
    errors = f'sum(rate({CALLS}{{{sel},status_code="STATUS_CODE_ERROR"}}[2m]))'
    quantile = "histogram_quantile({q}, sum by (le) (rate(" + BUCKETS + "{{" + sel + "}}[2m])))"
    return {
        "rps": total,
        "error_ratio": f"({errors} or 0 * {total}) / {total}",
        "p50_ms": quantile.format(q=0.5),
        "p95_ms": quantile.format(q=0.95),
        "p99_ms": quantile.format(q=0.99),
    }
