#!/usr/bin/env bash
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
#
# dispatch_cells.sh PLAN WORK MINUTES: send a plan's cells with sim-tools'
# ns3_tool.campaign (on PYTHONPATH, GH_TOKEN set), within the token's hour.
#
# At the plan's cap `dispatch` (without --wait) returns; it is called again
# every PAUSE seconds (default 120) until every cell is sent, or until MINUTES
# have passed. The time is checked between calls only: a killed call could leave
# a sent cell unrecorded in WORK/runs.tsv, and the next one would send it again.
#
# Exit 0: every cell is sent. 75: some are left, call again on a fresh token.
# Anything else: the driver failed.
set -euo pipefail

plan=$1 work=$2 end=$((SECONDS + $3 * 60))
err=$(mktemp)
trap 'rm -f "$err"' EXIT
while :; do
  rc=0
  python3 -P -m ns3_tool.campaign dispatch "$plan" --work "$work" 2> "$err" || rc=$?
  cat "$err" >&2
  [ "$rc" = 0 ] || exit "$rc"
  if grep -Eq '^all [0-9]+ job\(s\) dispatched' "$err"; then exit 0; fi
  grep -q '^cap .* reached;' "$err" || { echo "dispatch_cells: neither all sent nor at the cap" >&2; exit 1; }
  [ "$SECONDS" -lt "$end" ] || exit 75
  sleep "${PAUSE:-120}"
done
