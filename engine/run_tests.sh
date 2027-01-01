#!/bin/sh
# The engine's tests: build, check that the committed build is current, run.
set -e
cd "$(dirname "$0")/.."
python3 tools/build_engine.py --check
node --test engine/test/*.test.js
