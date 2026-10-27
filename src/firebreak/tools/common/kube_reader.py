"""Async wrapper around the kubernetes client, authenticated as `firebreak-reader`.

The kubernetes client is synchronous; calls run in a worker thread with a
timeout. Every call is scoped to the sandbox namespace.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from typing import Any

from firebreak.common.kube import service_account_api_client
from firebreak.tools.common.errors import ErrorCode, fail

READER_TOKEN_ENV = "FIREBREAK_READER_TOKEN"  # noqa: S105 - env var name, not a secret
CALL_TIMEOUT_S = 10.0


class KubeReader:
    def __init__(self, namespace: str, token: str | None = None, *, api_client: Any = None) -> None:
        """Production passes a token (guarded sandbox client); tests may inject `api_client`."""
        from kubernetes import client

        if api_client is None:
            token = token or os.environ.get(READER_TOKEN_ENV)
            if not token:
                raise RuntimeError(
                    f"{READER_TOKEN_ENV} is not set; start servers via `make servers`"
                )
            api_client = service_account_api_client(token)
        api = api_client
        self.namespace = namespace
        self.apps = client.AppsV1Api(api)
        self.core = client.CoreV1Api(api)
        self._api_exception = client.ApiException

    async def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, *args, **kwargs), timeout=CALL_TIMEOUT_S
            )
        except self._api_exception as err:
            if err.status == 404:
                raise fail(
                    ErrorCode.not_found, "object not found", "check the service name"
                ) from None
            raise fail(
                ErrorCode.backend_error,
                f"kubernetes API returned {err.status}",
                retryable=err.status in {429, 500, 503},
            ) from None

    async def deployment_names(self) -> list[str]:
        result = await self.call(self.apps.list_namespaced_deployment, self.namespace)
        return [d.metadata.name for d in result.items]

    async def deployment(self, name: str) -> Any:
        return await self.call(self.apps.read_namespaced_deployment, name, self.namespace)

    async def replica_sets(self, deployment: Any) -> list[Any]:
        """ReplicaSets owned by `deployment`, oldest revision first."""
        selector = ",".join(f"{k}={v}" for k, v in deployment.spec.selector.match_labels.items())
        result = await self.call(
            self.apps.list_namespaced_replica_set, self.namespace, label_selector=selector
        )
        owned = [
            rs
            for rs in result.items
            if any(o.uid == deployment.metadata.uid for o in rs.metadata.owner_references or [])
        ]
        return sorted(owned, key=revision_of)

    async def pods(self, deployment: Any) -> list[Any]:
        selector = ",".join(f"{k}={v}" for k, v in deployment.spec.selector.match_labels.items())
        result = await self.call(
            self.core.list_namespaced_pod, self.namespace, label_selector=selector
        )
        return list(result.items)

    async def events(self) -> list[Any]:
        result = await self.call(self.core.list_namespaced_event, self.namespace)
        return list(result.items)


def revision_of(obj: Any) -> int:
    annotations = obj.metadata.annotations or {}
    try:
        return int(annotations.get("deployment.kubernetes.io/revision", "0"))
    except ValueError:
        return 0
