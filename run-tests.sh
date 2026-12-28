#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if [[ ! -x .venv/bin/python ]]; then
  python -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
fi

if ! .venv/bin/python -c 'import pytest, ruff' >/dev/null 2>&1; then
  .venv/bin/python -m pip install -e '.[dev]'
fi

.venv/bin/python -m ruff check tankarr tests contrib
.venv/bin/python -m ruff format --check tankarr tests contrib

# Hosts that also run services: one suite at a time across repositories,
# leftovers on disk because /tmp may be RAM, and the suite is the first process
# to go when memory runs out. With earlyoom it starts only when it fits: about
# 1.8 GB for the suite plus the margin that earlyoom defends.
wait_for_turn() {
  [[ "$(uname -s)" == Linux && -z "${CI:-}" ]] || return 0
  command -v flock >/dev/null || return 0
  export TMPDIR="${TMPDIR:-/var/tmp}"
  local limit="${TEST_SUITE_WAIT:-3600}" free said=""
  exec 9>"${TEST_SUITE_LOCK:-/var/tmp/test-suite-$(id -u).lock}"
  if ! flock -n 9; then
    echo "Another test suite is running: waiting for it." >&2
    if ! flock -w "$limit" 9; then
      echo "Another test suite is still running: not started." >&2
      exit 75
    fi
  fi
  echo 500 2>/dev/null >/proc/self/oom_score_adj || true
  pgrep -x earlyoom >/dev/null || return 0
  local deadline=$((SECONDS + limit))
  while :; do
    free="$(awk '/^(MemAvailable|SwapFree):/ {kb += $2} END {print int(kb / 1024)}' \
      "${TEST_SUITE_MEMINFO:-/proc/meminfo}")"
    if ((free >= ${TEST_SUITE_FREE_MIB:-5000})); then return 0; fi
    if ((SECONDS >= deadline)); then
      echo "Not enough memory (${free} MiB with swap): not started." >&2
      exit 75
    fi
    if [[ -z "$said" ]]; then
      echo "Waiting for memory (${free} MiB with swap)." >&2
      said=1
    fi
    sleep 5
  done
}
wait_for_turn

.venv/bin/python -m pytest "$@"
