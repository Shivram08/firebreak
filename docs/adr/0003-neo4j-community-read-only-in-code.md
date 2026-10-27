# ADR 0003: Neo4j Community; topology reads are enforced in code, not by a role

- Status: accepted (user approved the deviation from hard rule 2's wording)
- Date: 2026-10-27

## Context

Hard rule 2 lists a "Neo4j reader role" among the read-only credentials for investigators. Neo4j Community Edition has a single user and no role-based access control; roles need Enterprise Edition, which is commercially licensed.

## Decision

Use Neo4j Community (Docker, ADR 0001). The topology server is read-only by construction:

1. Agents never get a Cypher passthrough. The tools (`get_dependencies`, `find_shared_dependencies`, `blast_radius`) run fixed, parameterized `MATCH` queries defined in code.
2. Sessions open with `default_access_mode=READ`, so Neo4j routes them as read transactions.
3. Tests: every topology query is checked to be read-only (no `CREATE`/`MERGE`/`SET`/`DELETE`/`REMOVE`/`CALL`/`LOAD`), and an integration test confirms a write attempt through the server's session fails.

Only `pipelines/build_topology` writes, using its own connection.

## Consequences

- The read-only guarantee holds by construction and tests, not by credentials. It's weaker than a role if the topology server's code were compromised, but agents can't reach Neo4j except through these fixed tools.
- If Enterprise or another graph store with roles is adopted later, revisit this ADR and restore credential-level enforcement.
