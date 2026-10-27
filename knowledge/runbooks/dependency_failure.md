---
title: A downstream dependency is down and its callers fail
fault_class: dependency_failure
---

## Symptoms
- Alerts fire on a caller, but the caller itself is healthy: its errors are failed calls to one dependency.
- The dependency has no ready replicas, no traffic of its own, or refuses connections.

## How to confirm
- Topology: follow the alerting service downstream. The deepest service on the failing path is the likely cause, not the one that alerted.
- Workload status of the dependency: 0 ready replicas, or desired replicas of 0. Check whether it was scaled down, rather than crashing.
- Metrics: the dependency's own request rate drops to zero while its callers' error ratios rise together.
- If several services alert at once, `find_shared_dependencies` on them often names the common dependency.

## Safe actions
- If the dependency was scaled to zero or below its normal replicas, `scale_deployment` it back to its baseline replica count.
- Don't act on the caller (restart, rollback, scale); it isn't the cause.

## Escalate when
- The dependency is crashing rather than scaled down, is stateful or protected, or comes back but its callers still fail.
