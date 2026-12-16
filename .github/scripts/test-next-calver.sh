#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 XeniaCloud
# SPDX-License-Identifier: MIT
#
# Self-test for next-calver.sh (XEN-479). Builds throwaway repositories with tags.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$here/next-calver.sh"
fail=0

run_case() { # name expected today style current tags...
  local name="$1" expected="$2" today="$3" style="$4" current="$5"; shift 5
  local dir; dir="$(mktemp -d)"
  ( cd "$dir" && git init -q . && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m x
    for t in "$@"; do git tag "$t"; done )
  local got
  got="$(cd "$dir" && TODAY="$today" bash "$script" "$style" $current 2>/dev/null || echo ERROR)"
  rm -rf "$dir"
  if [ "$got" = "$expected" ]; then echo "ok   $name"; else echo "FAIL $name: expected $expected, got $got"; fail=1; fi
}

run_case "talk first of day"            26.12.16.0 2026-12-16 talk ""         v26.11.20.0 v2.3.5 v34.0.3
run_case "talk second of day"           26.12.16.1 2026-12-16 talk ""         v26.12.16.0
run_case "talk untagged bump counts"    26.12.16.1 2026-12-16 talk 26.12.16.0 v26.11.20.0
run_case "talk skips a gap"             26.12.16.3 2026-12-16 talk ""         v26.12.16.0 v26.12.16.1 v26.12.16.2
run_case "files first of day"           26.12.16   2026-12-16 files ""        v26.11.19 v26.11.11.2
run_case "files second of day"          26.12.16.1 2026-12-16 files ""        v26.12.16
run_case "files third of day"           26.12.16.2 2026-12-16 files ""        v26.12.16 v26.12.16.1
run_case "ignores upstream tags"        27.1.5.0   2027-01-05 talk ""         v2.3.5 v34.0.3 v2.6.1
run_case "no leading zeros"             26.3.4     2026-03-04 files ""        v26.2.28
run_case "later tag is refused"         ERROR      2026-12-16 talk ""         v26.12.17.0
run_case "bad style is refused"         ERROR      2026-12-16 nope ""         v26.11.20.0

exit "$fail"
