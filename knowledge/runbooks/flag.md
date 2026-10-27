---
title: A feature flag change causes errors
fault_class: flag
---

## Symptoms
- A service starts failing a fraction of requests with no rollout, no config diff, and no resource pressure.
- Error messages or logs mention a feature flag, an experiment, or a toggled code path.

## How to confirm
- Rollout history and config diff: no change around the onset. That rules out deploy and config errors.
- Logs: new error templates that name a flag or a deliberately failing code path, starting at the onset.
- Metrics: a steady error ratio (often a round fraction of requests) without latency or CPU change.

## Safe actions
- Flags are controlled outside the action catalog; no rollback, restart, or scale reverts them.
- Prefer `escalate` to the flag owner, with the flag name as it appears in the logs, the onset, and the affected service.

## Escalate when
- Always, once the flag and onset are identified.
