#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 XeniaCloud
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# XEN-391: tests the "Verify the source run" step of xenia-windows-smoke.yml. The
# step's own PowerShell is pulled out of the workflow and run under pwsh with
# Invoke-RestMethod replaced by a function that serves fixtures, so what is tested
# is the shipped text, not a copy. Needs pwsh (preinstalled on ubuntu-latest).

set -uo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
pwsh_bin=${PWSH:-pwsh}

python3 - "$root/.github/workflows/xenia-windows-smoke.yml" "$tmp/step.ps1" <<'PY'
import sys, yaml
wf = yaml.safe_load(open(sys.argv[1]))
steps = [s for j in wf['jobs'].values() for s in j['steps']
         if s.get('name', '').startswith('Verify the source run')]
assert len(steps) == 1, 'step not found'
open(sys.argv[2], 'w').write(steps[0]['run'])
PY
[ $? -eq 0 ] || { echo "FAIL could not extract the step"; exit 1; }

cat > "$tmp/prelude.ps1" <<'PS'
function Invoke-RestMethod {
  param([hashtable]$Headers, [string]$Uri)
  if ($Uri -like '*/actions/runs/*') { return (Get-Content -Raw $env:FIX_RUN | ConvertFrom-Json) }
  if ($Uri -like '*/git/ref/tags/*') {
    if ($env:FIX_REF -eq 'MISSING') { throw 'Not Found' }
    return (Get-Content -Raw $env:FIX_REF | ConvertFrom-Json)
  }
  throw "unexpected $Uri"
}
PS
cat "$tmp/prelude.ps1" "$tmp/step.ps1" > "$tmp/all.ps1"

pass=0; failn=0
mkrun() { # name path head_branch event conclusion repo [head_sha]
	jq -n --arg n "$1" --arg p "$2" --arg b "$3" --arg e "$4" --arg c "$5" --arg r "$6" --arg s "${7:-abc123}" \
	 '{name:$n,path:$p,head_branch:$b,event:$e,conclusion:$c,head_sha:$s,repository:{full_name:$r},head_repository:{full_name:$r}}' > "$tmp/run.json"
}
mkref() { jq -n --arg r "$1" --arg t "$2" --arg s "$3" '{ref:$r,object:{type:$t,sha:$s}}' > "$tmp/ref.json"; }
check() { # check <ok|fail> <name> <run_id>
	local want="$1" name="$2" rid="${3:-42}"
	: > "$tmp/genv"
	if RUN_ID="$rid" GITHUB_REPOSITORY=Krateos-BV/talk-desktop GH_TOKEN=x GITHUB_ENV="$tmp/genv" \
	   FIX_RUN="$tmp/run.json" FIX_REF="${FIX_REF_OVERRIDE:-$tmp/ref.json}" \
	   "$pwsh_bin" -NoProfile -NonInteractive -File "$tmp/all.ps1" >"$tmp/out" 2>&1; then got=ok; else got=fail; fi
	if [ "$got" = "$want" ]; then echo "PASS $name"; pass=$((pass+1))
	else echo "FAIL $name (wanted $want, got $got)"; sed 's/^/    /' "$tmp/out"; failn=$((failn+1)); fi
}

R=Krateos-BV/talk-desktop
CI=.github/workflows/xenia-ci.yml; REL=.github/workflows/xenia-release.yml
mkref refs/tags/v26.12.1.0 commit abc123

mkrun 'Xenia CI (unsigned build)' $CI main push success $R
check ok   "CI run of main is accepted"
grep -q '^CANDIDATE_TAG=$' "$tmp/genv" && { echo "PASS CI run has no candidate tag"; pass=$((pass+1)); } || { echo "FAIL CI candidate tag"; failn=$((failn+1)); }
mkrun 'Xenia CI (unsigned build)' "$CI@refs/heads/main" main push success $R
check ok   "run.path with an @ref suffix is accepted"
mkrun 'Xenia Release' $REL v26.12.1.0 push success $R
check ok   "release run of a real tag is accepted"
grep -q '^CANDIDATE_TAG=v26.12.1.0$' "$tmp/genv" && { echo "PASS release run sets the candidate tag"; pass=$((pass+1)); } || { echo "FAIL release candidate tag"; failn=$((failn+1)); }

mkrun 'Xenia CI (unsigned build)' $CI main push success $R
check fail "run_id with a trailing newline" $'42\n'
check fail "run_id not numeric" 4x2
mkrun 'xenia ci (unsigned build)' $CI main push success $R
check fail "workflow name in the wrong case"
mkrun 'Xenia CI (unsigned build)' $CI Main push success $R
check fail "branch Main (case) is not main"
mkrun 'Xenia CI (unsigned build)' .github/workflows/other.yml main push success $R
check fail "right name, wrong workflow file"
mkrun 'Xenia CI (unsigned build)' .github/workflows/XENIA-CI.yml main push success $R
check fail "workflow file in the wrong case"
mkrun 'Xenia CI (unsigned build)' $CI main pull_request success $R
check fail "pull_request event"
mkrun 'Xenia CI (unsigned build)' $CI main push failure $R
check fail "run did not succeed"
mkrun 'Xenia CI (unsigned build)' $CI main push success Someone/fork
check fail "built from another repository"
mkrun 'Xenia Release' $REL v26.12.1.0 push success $R
FIX_REF_OVERRIDE=MISSING check fail "head_branch is not a tag (refs API 404)"
mkref refs/tags/v26.12.1.0 commit deadbeef
check fail "tag points at a different commit than the run"
mkref refs/tags/v26.12.1.0 tag deadbeef
check ok   "annotated tag: object is the tag, commit comparison skipped"
mkrun 'Xenia Release' $REL V26.12.1.0 push success $R
check fail "tag name V... (case) is not v..."
mkrun 'Xenia Release' $CI v26.12.1.0 push success $R
check fail "release name on the CI workflow file"

echo "$pass passed, $failn failed"; [ "$failn" -eq 0 ]
