.PHONY: install check test lint format typecheck migrate

install:
	uv sync --locked

check: lint typecheck test

test:
	uv run --locked pytest

lint:
	uv run --locked ruff check src tests
	uv run --locked ruff format --check src tests

format:
	uv run --locked ruff format src tests

typecheck:
	uv run --locked pyright

migrate:
	uv run --locked finance-worker migrate
