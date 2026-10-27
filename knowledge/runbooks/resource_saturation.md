---
title: A service is CPU-saturated and slow
fault_class: resource_saturation
---

## Symptoms
- A service's latency climbs steadily while its error ratio stays low at first; its callers slow down with it.
- CPU usage for the service's pods sits at or near its limit; requests queue.
- No new revision or config change around the onset.

## How to confirm
- Metrics: the service's p95 departs from its baseline, and pod CPU is pinned near the CPU limit (query pod CPU for the deployment).
- Topology: callers of the service show the latency rise one hop later; the service itself is the deepest slow node.
- Rollout history and config diff: nothing changed. A saturation without a deploy points to load or a noisy process, not a regression.
- Workload status: pods are running, not restarting. OOM kills mean memory pressure, a different problem.

## Safe actions
- `scale_deployment` the saturated service, within policy bounds (at most 2x its baseline replicas). More replicas add CPU capacity.
- Do not roll back: with no new revision there is nothing to roll back to.

## Escalate when
- Scaling doesn't bring latency back toward baseline, the service is stateful or protected, or saturation spreads to many services (a node-level problem).
