# Recipes are single commands so they run under cmd.exe (native Windows) and sh alike.
.PHONY: lint test env up down status faults inject clear servers pipelines

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy --strict src faults scripts pipelines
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

faults:
	uv run python -m faults.cli list

inject:
	uv run python -m faults.cli inject $(FAULT)

clear:
	uv run python -m faults.cli clear

servers:
	uv run python -m scripts.servers run

pipelines:
	uv run python -m scripts.pipelines
