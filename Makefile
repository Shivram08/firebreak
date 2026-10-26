# Recipes are single commands so they run under cmd.exe (native Windows) and sh alike.
.PHONY: lint test env up down status

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy --strict src faults scripts
	uv run lint-imports

test:
	uv run pytest

env:
	uv run python scripts/sandbox.py env

up:
	uv run python scripts/sandbox.py up

down:
	uv run python scripts/sandbox.py down

status:
	uv run python scripts/sandbox.py status
