"""Sandbox guard for every Kubernetes access (hard rule 1).

`assert_sandbox_context()` must run before any k8s client is created or any
`kubectl`/`helm` command is built. The only supported entry points are
`new_api_client()` and `kubectl_cmd()`/`helm_cmd()`, which call it for you.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

SANDBOX_CONTEXT = "kind-firebreak"

# context name -> whether its API server must be on a loopback address.
# Phase 6 adds "gke-firebreak-sandbox" (not loopback).
ALLOWED_CONTEXTS: Mapping[str, bool] = {SANDBOX_CONTEXT: True}


class SandboxContextError(RuntimeError):
    """Raised when a k8s operation would target anything but the sandbox."""


@dataclass(frozen=True)
class SandboxContext:
    name: str
    server: str
    # base64 PEM from the kubeconfig cluster entry; None if the kubeconfig has none
    ca_data: str | None = None


def _kubeconfig_paths(kubeconfig: str | os.PathLike[str] | None) -> list[Path]:
    if kubeconfig is not None:
        return [Path(kubeconfig)]
    env = os.environ.get("KUBECONFIG")
    if env:
        return [Path(p) for p in env.split(os.pathsep) if p]
    return [Path.home() / ".kube" / "config"]


def _load_merged(paths: Sequence[Path]) -> dict[str, Any]:
    """Merge kubeconfig files the way kubectl does: first definition of a name wins."""
    merged: dict[str, Any] = {"current-context": None, "contexts": {}, "clusters": {}}
    for path in paths:
        if not path.is_file():
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if merged["current-context"] is None and doc.get("current-context"):
            merged["current-context"] = doc["current-context"]
        for key in ("contexts", "clusters"):
            for entry in doc.get(key) or []:
                merged[key].setdefault(entry.get("name"), entry.get(key[:-1]) or {})
    return merged


def _is_loopback(server: str) -> bool:
    host = urlparse(server).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def assert_sandbox_context(
    context: str | None = None,
    kubeconfig: str | os.PathLike[str] | None = None,
) -> SandboxContext:
    """Return the resolved sandbox context, or raise `SandboxContextError`.

    `context=None` means the kubeconfig's current context, which must itself be
    a sandbox context. Pass `context` explicitly to target the sandbox no matter
    what the current context is.
    """
    cfg = _load_merged(_kubeconfig_paths(kubeconfig))
    name = context or cfg["current-context"]
    if name not in ALLOWED_CONTEXTS:
        raise SandboxContextError(
            f"refusing kube context {name!r}; allowed: {sorted(ALLOWED_CONTEXTS)}"
        )
    ctx = cfg["contexts"].get(name)
    if ctx is None:
        raise SandboxContextError(f"kube context {name!r} not found in kubeconfig")
    cluster = cfg["clusters"].get(ctx.get("cluster"))
    server = (cluster or {}).get("server", "")
    if not server:
        raise SandboxContextError(f"kube context {name!r} has no cluster server")
    if ALLOWED_CONTEXTS[name] and not _is_loopback(server):
        raise SandboxContextError(f"kube context {name!r} points at non-loopback server {server!r}")
    return SandboxContext(
        name=name, server=server, ca_data=cluster.get("certificate-authority-data")
    )


def new_api_client(context: str = SANDBOX_CONTEXT) -> Any:
    """Create a kubernetes `ApiClient` for the sandbox, after the guard passes."""
    from kubernetes import config  # imported late so nothing builds a client unguarded

    resolved = assert_sandbox_context(context)
    return config.new_client_from_config(context=resolved.name)  # type: ignore[no-untyped-call]


def service_account_api_client(token: str, context: str = SANDBOX_CONTEXT) -> Any:
    """An `ApiClient` that authenticates as a ServiceAccount (e.g. `firebreak-reader`).

    Tool servers use this, never the admin kubeconfig, so RBAC on the
    ServiceAccount is what limits them (hard rule 2). The guard still runs
    first, and TLS is verified against the sandbox cluster's own CA.
    """
    from kubernetes import client  # imported late so nothing builds a client unguarded

    resolved = assert_sandbox_context(context)
    if not resolved.ca_data:
        raise SandboxContextError(f"kube context {resolved.name!r} has no inline CA data")
    ca = Path(tempfile.gettempdir()) / f"firebreak-{resolved.name}-ca.crt"
    ca.write_bytes(base64.b64decode(resolved.ca_data))
    cfg = client.Configuration()
    cfg.host = resolved.server
    cfg.ssl_ca_cert = str(ca)
    cfg.api_key = {"authorization": token}
    cfg.api_key_prefix = {"authorization": "Bearer"}
    return client.ApiClient(cfg)


def kubectl_cmd(*args: str, context: str = SANDBOX_CONTEXT) -> list[str]:
    """Build a `kubectl` argv pinned to the sandbox context."""
    resolved = assert_sandbox_context(context)
    return ["kubectl", "--context", resolved.name, *args]


def helm_cmd(*args: str, context: str = SANDBOX_CONTEXT) -> list[str]:
    """Build a `helm` argv pinned to the sandbox context."""
    resolved = assert_sandbox_context(context)
    return ["helm", "--kube-context", resolved.name, *args]
