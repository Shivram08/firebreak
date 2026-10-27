"""Typed loaders for the YAML files in config/."""

from __future__ import annotations

from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerPort(_Frozen):
    port: int


class Backends(_Frozen):
    prometheus_url: str
    elasticsearch_url: str
    neo4j_uri: str
    qdrant_url: str
    jaeger_url: str


class ServersConfig(_Frozen):
    servers: dict[str, ServerPort]
    backends: Backends
    namespace: str
    excluded_services: frozenset[str]


@cache
def servers_config(path: Path = CONFIG_DIR / "servers.yaml") -> ServersConfig:
    return ServersConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
