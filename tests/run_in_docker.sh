#!/bin/sh
# Run the test suite inside a container so the local beets env is untouched.
# Set GETLRC_LIVE=1 on the host to also run the live lrclib.net smoke test.
set -e
cd "$(dirname "$0")/.."
docker build -q -t beets-getlrc-test . >/dev/null
docker run --rm -v "$PWD":/src -w /src -e BEETSDIR=/tmp/beets-test \
  ${GETLRC_LIVE:+-e GETLRC_LIVE=1} beets-getlrc-test \
  sh -c 'python -m pytest tests/test_*.py -q && python tests/verify_fixes.py'