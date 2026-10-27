"""Bring the sandbox up or down: kind + OTel Demo + Elasticsearch + Chaos Mesh + Postgres.

Every kubectl/helm call goes through `firebreak.common.kube`, which pins the
`kind-firebreak` context (hard rule 1). Secrets come from `.env`; `env` creates
any that are missing.

    uv run python scripts/sandbox.py env|up|down|status
"""

from __future__ import annotations

import base64
import json
import secrets
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import typer
import yaml

from firebreak.common.kube import helm_cmd, kubectl_cmd

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
KIND_CONFIG = ROOT / "infra" / "kind" / "cluster.yaml"
# Fault images, built locally and loaded into kind (never pushed): tag -> build dir.
HARNESS_IMAGES = {
    "ghcr.io/open-telemetry/demo:3.1.1-currency": ROOT / "faults/images/currency-regression",
}
HELM_DIR = ROOT / "infra" / "helm"
RBAC_DIR = ROOT / "infra" / "rbac"
COMPOSE = [
    "docker",
    "compose",
    "-f",
    str(ROOT / "infra/docker/compose.yaml"),
    "--env-file",
    str(ENV_FILE),
]
CLUSTER = "firebreak"

CHARTS = {
    "open-telemetry": "https://open-telemetry.github.io/opentelemetry-helm-charts",
    "chaos-mesh": "https://charts.chaos-mesh.org",
    "elastic": "https://helm.elastic.co",
}
OTEL_DEMO_VERSION = "0.42.6"
CHAOS_MESH_VERSION = "2.8.6"
ECK_VERSION = "3.5.0"

SECRET_KEYS = [
    "ES_COLLECTOR_PASSWORD",
    "ES_READER_PASSWORD",
    "POSTGRES_ADMIN_PASSWORD",
    "GT_WRITER_PASSWORD",
    "GT_READER_PASSWORD",
    "APP_DB_PASSWORD",
    "NEO4J_PASSWORD",
    "QDRANT_API_KEY",
    "QDRANT_READ_ONLY_API_KEY",
]

# (namespace, existing ClusterIP service, port, nodePort) -> 127.0.0.1 via infra/kind/cluster.yaml
HOST_PORTS = [
    ("otel-demo", "prometheus", 9090, 30090),
    ("elastic", "firebreak-es-http", 9200, 30920),
    ("otel-demo", "jaeger", 16686, 30686),
    ("otel-demo", "frontend-proxy", 8080, 30080),
    ("otel-demo", "load-generator", 8089, 30089),
]

app = typer.Typer(no_args_is_help=True)


def run(
    cmd: list[str], *, stdin: str | None = None, timeout: float = 900, check: bool = True
) -> str:
    typer.echo(f"$ {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        typer.echo(proc.stdout + proc.stderr, err=True)
        raise typer.Exit(proc.returncode)
    return proc.stdout


def read_env() -> dict[str, str]:
    if not ENV_FILE.exists():
        return {}
    pairs = (line.split("=", 1) for line in ENV_FILE.read_text().splitlines() if "=" in line)
    return {k.strip(): v.strip() for k, v in pairs if not k.lstrip().startswith("#")}


def kube_apply(manifest: dict[str, Any] | str) -> None:
    body = manifest if isinstance(manifest, str) else yaml.safe_dump(manifest)
    run(kubectl_cmd("apply", "-f", "-"), stdin=body)


def secret(
    namespace: str, name: str, data: dict[str, str], type_: str = "Opaque"
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": type_,
        "metadata": {"name": name, "namespace": namespace},
        "stringData": data,
    }


@app.command()
def env() -> None:
    """Create .env with random secrets for any key that is missing."""
    existing = read_env()
    missing = [k for k in SECRET_KEYS if not existing.get(k)]
    if not missing:
        typer.echo(".env already complete")
        return
    with ENV_FILE.open("a", encoding="utf-8") as f:
        for key in missing:
            f.write(f"{key}={secrets.token_urlsafe(24)}\n")
    typer.echo(f"wrote {len(missing)} secret(s) to {ENV_FILE.name}")


def harness_images() -> None:
    for tag, context in HARNESS_IMAGES.items():
        run(["docker", "build", "-q", "-t", tag, str(context)], timeout=600)
        run(["kind", "load", "docker-image", tag, "--name", CLUSTER], timeout=600)


def create_cluster() -> None:
    clusters = run(["kind", "get", "clusters"]).split()
    if CLUSTER in clusters:
        typer.echo(f"kind cluster {CLUSTER!r} exists")
        return
    run(["kind", "create", "cluster", "--config", str(KIND_CONFIG), "--wait", "120s"], timeout=600)


def namespaces() -> None:
    for ns in ("otel-demo", "elastic", "elastic-system", "chaos-mesh", "firebreak"):
        kube_apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
    # Chaos Mesh runs with enableFilterNamespace: only this namespace is injectable.
    run(
        kubectl_cmd(
            "annotate", "namespace", "otel-demo", "chaos-mesh.org/inject=enabled", "--overwrite"
        )
    )


def rbac() -> None:
    for manifest in sorted(RBAC_DIR.glob("*.yaml")):
        kube_apply(manifest.read_text())


def app_secrets(cfg: dict[str, str]) -> None:
    for user, key, role in (
        ("sandbox-logs-writer", "ES_COLLECTOR_PASSWORD", "sandbox_logs_writer"),
        ("sandbox-logs-reader", "ES_READER_PASSWORD", "sandbox_logs_reader"),
    ):
        kube_apply(
            secret(
                "elastic",
                f"es-user-{user}",
                {"username": user, "password": cfg[key], "roles": role},
                "kubernetes.io/basic-auth",
            )
        )
    kube_apply(
        secret("otel-demo", "es-collector-credentials", {"password": cfg["ES_COLLECTOR_PASSWORD"]})
    )


def helm_repos() -> None:
    for name, url in CHARTS.items():
        run(helm_cmd("repo", "add", name, url, "--force-update"))
    run(helm_cmd("repo", "update"), timeout=300)


def install_chaos_mesh() -> None:
    run(
        helm_cmd(
            "upgrade", "--install", "chaos-mesh", "chaos-mesh/chaos-mesh",
            "--version", CHAOS_MESH_VERSION, "-n", "chaos-mesh",
            "-f", str(HELM_DIR / "chaos-mesh" / "values.yaml"),
            "--wait", "--timeout", "10m",
        ),
        timeout=700,
    )  # fmt: skip


def install_elasticsearch() -> None:
    run(
        helm_cmd(
            "upgrade", "--install", "eck-operator", "elastic/eck-operator",
            "--version", ECK_VERSION, "-n", "elastic-system",
            "-f", str(HELM_DIR / "elasticsearch" / "eck-operator-values.yaml"),
            "--wait", "--timeout", "5m",
        ),
        timeout=400,
    )  # fmt: skip
    kube_apply((HELM_DIR / "elasticsearch" / "elasticsearch.yaml").read_text())
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        phase = run(
            kubectl_cmd(
                "-n",
                "elastic",
                "get",
                "elasticsearch",
                "firebreak",
                "-o",
                "jsonpath={.status.phase}",
            ),
            check=False,
        )
        if phase.strip() == "Ready":
            return
        time.sleep(10)
    typer.echo("Elasticsearch did not become Ready in 15 minutes", err=True)
    raise typer.Exit(1)


def _demo_images() -> list[str]:
    rendered = run(
        helm_cmd(
            "template", "otel-demo", "open-telemetry/opentelemetry-demo",
            "--version", OTEL_DEMO_VERSION, "-n", "otel-demo",
            "-f", str(HELM_DIR / "otel-demo" / "values.yaml"),
        )
    )  # fmt: skip
    images: set[str] = set()
    for doc in yaml.safe_load_all(rendered):
        pod = (doc or {}).get("spec", {}).get("template", {}).get("spec", {})
        for c in pod.get("containers", []) + pod.get("initContainers", []):
            images.add(c["image"])
    return sorted(images)


def preload_images() -> None:
    """Pull demo images inside the kind node, in parallel, before the install.

    The kubelet pulls one image at a time, which blows the Deployments'
    10-minute progress deadline on a cold cluster. `kind load` from the host
    is not an option: Docker Desktop's containerd store keeps multi-platform
    indexes without the other platforms' layers, and the import fails.
    """
    node = f"{CLUSTER}-control-plane"
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(
            pool.map(
                lambda img: run(["docker", "exec", node, "crictl", "pull", img], timeout=900),
                _demo_images(),
            )
        )


def install_otel_demo() -> None:
    run(
        helm_cmd(
            "upgrade", "--install", "otel-demo", "open-telemetry/opentelemetry-demo",
            "--version", OTEL_DEMO_VERSION, "-n", "otel-demo",
            "-f", str(HELM_DIR / "otel-demo" / "values.yaml"),
            "--wait", "--timeout", "20m",
            # Reclaim fields a stray `kubectl patch` may own (it once broke an upgrade).
            "--force-conflicts",
        ),
        timeout=1300,
    )  # fmt: skip


def host_ports(namespace: str) -> None:
    """NodePort twins of chart services, reusing each service's own selector."""
    for ns, name, port, node_port in HOST_PORTS:
        if ns != namespace:
            continue
        src = json.loads(run(kubectl_cmd("-n", ns, "get", "service", name, "-o", "json")))
        kube_apply(
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": f"{name}-host", "namespace": ns},
                "spec": {
                    "type": "NodePort",
                    "selector": src["spec"]["selector"],
                    "ports": [{"port": port, "targetPort": port, "nodePort": node_port}],
                },
            }
        )


def es_admin(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """Harness-only call as the ECK `elastic` superuser, through the host port."""
    raw = run(
        kubectl_cmd(
            "-n",
            "elastic",
            "get",
            "secret",
            "firebreak-es-elastic-user",
            "-o",
            "jsonpath={.data.elastic}",
        )
    )
    auth = base64.b64encode(b"elastic:" + base64.b64decode(raw)).decode()
    req = urllib.request.Request(
        f"https://127.0.0.1:19200{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
    )
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # sandbox: ECK self-signed CA
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:  # noqa: S310
        return json.loads(resp.read() or b"null")


def wait_for_host_port(url: str, timeout_s: float = 120) -> None:
    """A fresh NodePort accepts connections before kube-proxy forwards them; wait for a reply."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            urllib.request.urlopen(url, context=ctx, timeout=5).close()  # noqa: S310
            return
        except urllib.error.HTTPError:
            return  # any HTTP status (e.g. 401) means the backend answered
        except (urllib.error.URLError, OSError):
            if time.monotonic() > deadline:
                raise
            time.sleep(3)


SANDBOX_LOGS_TEMPLATE: dict[str, Any] = {
    "index_patterns": ["sandbox-logs-*"],
    "data_stream": {},
    "priority": 200,
    "composed_of": [
        "logs@mappings",
        "logs@settings",
        "otel@mappings",
        "otel@settings",
        "logs-otel@mappings",
        "semconv-resource-to-ecs@mappings",
        "ecs@mappings",
    ],
    # Single node: replicas would leave every log index yellow.
    "template": {"settings": {"number_of_replicas": 0}},
}


def es_index_template() -> None:
    """Daily `sandbox-logs-YYYY.MM.DD` data streams with ES's built-in OTel mappings.

    The exporter's otel mode bulk-writes with require_data_stream=true, so a plain
    index template gets 404s. The components mirror the built-in
    `logs-otel@template`, minus its `@custom` hooks.
    """
    wait_for_host_port("https://127.0.0.1:19200/")
    # ES reports ready before it installs its built-in component templates; a
    # template composed of missing components is rejected with 400.
    deadline = time.monotonic() + 180
    while True:
        try:
            names = SANDBOX_LOGS_TEMPLATE["composed_of"]
            es_admin("GET", f"/_component_template/{','.join(names)}")
            break
        except urllib.error.HTTPError:
            if time.monotonic() > deadline:
                raise
            time.sleep(3)
    es_admin("PUT", "/_index_template/sandbox-logs", SANDBOX_LOGS_TEMPLATE)


APP_MIGRATIONS = ["003_app_baselines.sql"]  # idempotent; 001/002 run only on a fresh volume


def app_migrations() -> None:
    """Re-apply idempotent app-schema SQL, so existing volumes pick up new tables."""
    for name in APP_MIGRATIONS:
        run(
            [
                "docker", "compose", "-f", str(ROOT / "infra/docker/compose.yaml"),
                "--env-file", str(ENV_FILE), "exec", "-T", "postgres",
                "psql", "-v", "ON_ERROR_STOP=1", "-U", "firebreak_admin", "-d", "firebreak",
                "-f", f"/firebreak-sql/{name}",
            ]
        )  # fmt: skip


@app.command()
def up() -> None:
    """Create or update the whole sandbox. Idempotent."""
    env()
    cfg = read_env()
    run([*COMPOSE, "up", "-d", "--wait"], timeout=300)
    app_migrations()
    create_cluster()
    harness_images()
    namespaces()
    rbac()
    app_secrets(cfg)
    helm_repos()
    install_chaos_mesh()
    install_elasticsearch()
    host_ports("elastic")
    es_index_template()
    preload_images()
    install_otel_demo()
    host_ports("otel-demo")
    typer.echo("sandbox up; run `make status` to check logs and metrics are flowing")


@app.command()
def down() -> None:
    """Delete the kind cluster and stop the data stores (their volumes are kept)."""
    run(["kind", "delete", "cluster", "--name", CLUSTER], timeout=300)
    run([*COMPOSE, "down"], timeout=120)


@app.command()
def status() -> None:
    """Report whether sandbox logs and RED metrics are flowing."""
    typer.echo(run(kubectl_cmd("-n", "otel-demo", "get", "deploy")))
    count = es_admin("GET", "/sandbox-logs-*/_count")
    typer.echo(f"sandbox-logs-* documents: {count['count']}")
    by_service = es_admin(
        "POST",
        "/sandbox-logs-*/_search",
        {
            "size": 0,
            "aggs": {"svc": {"terms": {"field": "resource.attributes.service.name", "size": 50}}},
        },
    )
    buckets = by_service.get("aggregations", {}).get("svc", {}).get("buckets", [])
    typer.echo("logs by service: " + ", ".join(f"{b['key']}={b['doc_count']}" for b in buckets))
    with urllib.request.urlopen(
        "http://127.0.0.1:19090/api/v1/label/__name__/values", timeout=30
    ) as resp:
        names = json.loads(resp.read())["data"]
    span_metrics = sorted(n for n in names if "span_metrics" in n or "spanmetrics" in n)
    typer.echo("span metrics: " + (", ".join(span_metrics) or "NONE"))


if __name__ == "__main__":
    app()
