# ADR 0001: Data stores run in Docker, outside the kind cluster

- Status: accepted
- Date: 2026-10-26

## Context

The dev machine is native Windows with 15.4 GB of RAM. The sandbox cluster (`kind-firebreak`) already carries the OpenTelemetry Demo with its Prometheus and Jaeger, Elasticsearch, and Chaos Mesh. firebreak's own stores (Postgres now; Neo4j and Qdrant from Phase 1) would add several GB if scheduled inside kind, and anything inside the cluster is also inside the fault blast radius: a StressChaos or a node-pressure eviction could take down the ground-truth recorder or the checkpointer mid-run.

## Decision

Run Postgres, Neo4j, and Qdrant as plain Docker containers via `infra/docker/compose.yaml`, on the host Docker engine, not in kind.

- `make up` starts the compose stack alongside the cluster; `make down` stops both.
- Elasticsearch stays in the cluster (namespace `elastic`), because the OTel collector ships sandbox logs to it and it is part of the observed system.
- Ports are bound to `127.0.0.1` only. Credentials come from `.env`.
- Role separation (`gt_writer`, `gt_reader`, agent roles with no grants on `ground_truth`) is created by init SQL in `infra/docker/postgres/init/`, so it is identical on every fresh volume.

## Consequences

- Faults injected into the cluster cannot touch firebreak's state or the ground truth.
- Lower memory pressure on kind; the stores can be stopped independently.
- In-cluster components (Phase 6 deployment) reach the stores via `host.docker.internal`; on GKE they will be managed services or in-cluster StatefulSets, revisited then.
- Testcontainers-based integration tests are unaffected; they start their own throwaway containers.
