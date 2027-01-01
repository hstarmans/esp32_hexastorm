#!/usr/bin/env bash
set -euo pipefail

# Run the exact same checks as .github/workflows/ci.yml ("Python Tests & Lint").
echo "==> Running pytest"
uv run pytest

echo "==> Running ruff"
uv run ruff check src docker

echo "==> Running pyrefly"
uv run pyrefly check

echo "==> All local CI checks passed."
