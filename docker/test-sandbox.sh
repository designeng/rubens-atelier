#!/bin/sh
# Runs inside the worker image, the repository mounted read-only at /src (`make test-sandbox`).
set -e
mkdir /tmp/repo
cd /src
cp -r app tests workflows prompts migrations pyproject.toml uv.lock alembic.ini /tmp/repo/
cd /tmp/repo
UV_PROJECT_ENVIRONMENT=/tmp/venv uv sync --frozen -q
REQUIRE_SANDBOX=1 /tmp/venv/bin/pytest -q -rs -p no:cacheprovider tests/test_verify.py tests/test_boundaries.py tests/test_agent_sandbox.py
