#!/usr/bin/env bash
# W7 live gate (design section 9.2 empirical run mode): the real-pi smoke
# suites (RPC full-turn, session recovery, G4 half-line tolerance).
# These need a real pi binary and an in-process mock gateway, so they are
# NOT part of CI (make test) and run via make smoke: in-image
# /usr/local/bin/pi is guaranteed; on a host set PI_SMOKE_PI_BIN or put
# pi on PATH.
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v pi >/dev/null 2>&1 && [ -z "${PI_SMOKE_PI_BIN:-}" ]; then
  echo "live-gate: no pi binary found (set PI_SMOKE_PI_BIN or put pi on PATH)" >&2
  exit 78
fi
echo "live-gate: pi = ${PI_SMOKE_PI_BIN:-$(command -v pi)}"
python3 -m unittest -v \
  tests.test_pi_rpc_smoke \
  tests.test_pi_session_recovery_smoke \
  tests.test_pi_half_line_smoke
