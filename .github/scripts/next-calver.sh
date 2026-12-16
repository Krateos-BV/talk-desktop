#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 XeniaCloud
# SPDX-License-Identifier: MIT
#
# Next Xenia CalVer release version (XEN-479). Prints the version WITHOUT the "v".
#
#   next-calver.sh <style> [current-version]
#
#   style  talk   YY.M.D.N  N counts from 0 (26.11.19.0, then 26.11.19.1)
#          files  YY.M.D    first of the day, then YY.M.D.N with N from 1
#                           (26.11.18, then 26.11.18.1)
#   current-version  optional: a version already in use that is not tagged yet,
#                    for talk the package.json version of a merged bump.
#
# "In use" is every tag v2[6-9].M.D[.N] in this repository plus current-version. The
# glob is deliberately narrow: both forks carry upstream tags (v2.3.5, v34.0.3) that
# must never be read as releases. A version later than today is refused, because a
# date that runs backwards would make the update check think installed clients are
# newer than the release.
#
# TODAY (YYYY-MM-DD) overrides the UTC date, for tests only.
set -euo pipefail

style="${1:-}"
current="${2:-}"
case "$style" in talk | files) ;; *) echo "usage: $0 talk|files [current-version]" >&2; exit 2 ;; esac

today="${TODAY:-$(date -u +%F)}"
IFS=- read -r y m d <<<"$today"
yy=$((10#$y % 100)); mm=$((10#$m)); dd=$((10#$d))
base="${yy}.${mm}.${dd}"
today_key=$((yy * 10000 + mm * 100 + dd))

used="$(git tag -l 'v2[6-9].*' | sed 's/^v//' | grep -E '^2[6-9]\.([1-9]|1[0-2])\.([1-9]|[12][0-9]|3[01])(\.[0-9]+)?$' || true)"
[ -z "$current" ] || used="$(printf '%s\n%s\n' "$used" "$current")"

# Refuse a clock or a tag that is ahead of today.
while IFS= read -r v; do
  [ -n "$v" ] || continue
  IFS=. read -r a b c _ <<<"$v"
  key=$((a * 10000 + b * 100 + c))
  if [ "$key" -gt "$today_key" ]; then
    echo "error: version $v is later than today ($today); refusing to go backwards" >&2
    exit 1
  fi
done <<<"$used"

taken() { printf '%s\n' "$used" | grep -qxF "$1"; }

if [ "$style" = talk ]; then n=0; else n=-1; fi
while :; do
  if [ "$n" -lt 0 ]; then cand="$base"; else cand="${base}.${n}"; fi
  taken "$cand" || break
  if [ "$n" -lt 0 ]; then n=1; else n=$((n + 1)); fi
done
echo "$cand"
