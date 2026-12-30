#!/bin/bash
# tests/smoke.sh <image>: test in the image, as the app user, without internet access.
set -eu
docker run --rm --init --network none --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp --shm-size 1g \
  -v "$(cd "$(dirname "$0")/.." && pwd):/src:ro" "${1:?image}" python3 /src/tests/test_browser.py
