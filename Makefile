# Recipes are single commands so they run under cmd.exe (native Windows) and sh alike.
.PHONY: lint test

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy --strict src faults
	uv run lint-imports

test:
	uv run pytest
