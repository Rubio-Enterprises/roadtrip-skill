#!/bin/sh
set -eu
uv run --frozen pytest --strict-markers --junitxml=reports/test/junit.xml "$@"
