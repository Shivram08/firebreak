# Design log

Append-only. Newest entries at the bottom. Each entry: what changed, what failed, why.

## 2026-10-26: Project setup

- Repo initialized; `DESIGN.md` moved to `docs/` to match the layout in CLAUDE.md.
- **Dev environment: native Windows**, not WSL2. Installed `kind`, `helm`, and GNU `make` (ezwinports) via winget. Make recipes stay single commands that delegate to `uv run` / Python so they work under cmd and sh alike.
- **Data stores in Docker**, outside kind (ADR 0001). Machine has 15.4 GB RAM, so the cluster will run a trimmed OTel Demo (design §3.1, first mitigation).
- Python 3.12 installed through `uv`; system Pythons (3.11, 3.13) are not used.
- Code is pushed to GitHub at the end of each phase.
