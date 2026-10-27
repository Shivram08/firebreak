---
title: A config change points a service at the wrong place
fault_class: config_error
---

## Symptoms
- After a rollout, one service fails calls to a dependency it used to reach fine: connection refused, unknown host, or wrong-port errors.
- The dependency itself is healthy and other callers reach it normally.

## How to confirm
- Rollout history: a new revision near the onset whose change-cause mentions configuration, an address, a port, or a migration.
- Config diff: an environment variable or argument changed, typically an upstream address, hostname, or port; the image may be unchanged.
- Logs: the service may print its resolved configuration at startup; compare it with the previous revision's values. Error templates name the target it can't reach.
- Metrics: the service's error ratio jumps at the rollout; the dependency's own error ratio stays at baseline.

## Safe actions
- `rollback_deployment` to the previous revision, which restores the last working configuration.
- Don't scale or restart: every new pod reads the same wrong value.

## Escalate when
- The previous configuration was also wrong, the change touched several services, or rollback isn't possible.
