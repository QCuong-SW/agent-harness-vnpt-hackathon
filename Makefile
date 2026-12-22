.PHONY: install lint format typecheck test clean

install:
	pip install -e ".[dev]"

lint:
	ruff check conflict_roi tests scripts

format:
	ruff format conflict_roi tests scripts

typecheck:
	mypy conflict_roi

test:
	pytest -v

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .mypy_cache .ruff_cache build dist *.egg-info
