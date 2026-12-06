.PHONY: check release-check test check-techtree

# Every gate, run before each commit and in CI:
# formatting, lint, strict types, unit tests, defend invariants, and base wheel verification.
check:
	uv run ruff format --check
	uv run ruff check
	uv run mypy
	uv run pytest
	uv run scripts/verify_defend_invariants.py
	uv run scripts/check_wheel.py

test:
	uv run pytest

# Verify the optional regents-techtree plugin package alongside ReleaseCore digests.
check-techtree:
	PYTHONPATH=src:packages/regents-techtree/src:scripts/techtree uv run scripts/techtree/verify_release_core.py

# Before publishing: all local gates plus read-only live smoke tests against https://regents.sh.
release-check: check
	uv run scripts/check_live.py
