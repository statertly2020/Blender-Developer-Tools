#!/usr/bin/env bash
# Release gate: exit non-zero unless CI evidence for $SHA is green.
#
#   1. Validate (push event) finished and succeeded on exactly this SHA.
#   2. If the SHA was merged from a PR, every check on that PR passed or was
#      skipped (that includes the PR's Blender Smoke run).
#   3. If it was a direct push, Blender Smoke (push event) finished and
#      succeeded on this SHA -- unless every file the push changed matches the
#      workflow's paths-ignore, in which case no smoke run exists to wait for.
#   4. The release ships every commit since the last tag, not only this push
#      (#546). So when this push has no Blender Smoke (or Content Smoke) run of
#      its own, the newest such run on an earlier commit in RANGE_BASE..SHA
#      must have succeeded: a docs-only push must not release code whose smoke
#      run failed. A PR merge is checked the same way after its PR checks
#      (#592).
#
# Env: GH_TOKEN, SHA, GITHUB_REPOSITORY. Optional: BEFORE (the push's previous
# head, to diff the whole push), RANGE_BASE (the last release tag; unset skips
# rule 4), GATE_EVENT (default push), GATE_TIMEOUT seconds
# for Validate (default 1500), SMOKE_TIMEOUT seconds (default 5400: the smoke
# job's 75-minute timeout-minutes plus 15 minutes for queueing), GATE_POLL
# seconds (default 20), GATE_RETRIES (attempts per gh call, default 3),
# GATE_RETRY_SLEEP seconds between attempts (default 2).
#
# Every gh read goes through a retry (#617): a rate limit, a 5xx or a dropped
# connection used to either abort the script with no explanation or, worse,
# look like "no run yet" and spin until the timeout. Transient failures are
# retried; a read that still fails fails the gate closed with a ::error:: that
# names what could not be read.
set -euo pipefail

repo="${GITHUB_REPOSITORY:?}"
sha="${SHA:?}"
event="${GATE_EVENT:-push}"

# gh_retry ARGS...: run `gh "$@"`, retrying a non-zero exit.
# stdout is buffered and printed only by the attempt that succeeded, so a
# failed attempt can never leak a partial result to the caller. Returns gh's
# exit status once the attempts run out, which the callers see as a plain
# non-zero status -- the `if` keeps it from tripping errexit inside here, the
# callers decide what a permanent failure means.
gh_retry() {
  local attempts="${GATE_RETRIES:-3}" pause="${GATE_RETRY_SLEEP:-2}"
  local i=1 rc out
  case "$attempts" in
    ''|*[!0-9]*|0) attempts=1 ;;
  esac
  while :; do
    if out=$(gh "$@"); then
      printf '%s\n' "$out"
      return 0
    else
      rc=$?
    fi
    if [ "$i" -ge "$attempts" ]; then
      return "$rc"
    fi
    echo "gh $1 ${2:-} failed (exit $rc); attempt $i/$attempts" >&2
    sleep "$pause"
    i=$((i + 1))
  done
}

# wait_green WORKFLOW_FILE LABEL TIMEOUT [COMMIT]: poll until the newest run of
# the workflow on COMMIT (default $sha) completes, then require success.
wait_green() {
  local wf="$1" label="$2" deadline=$((SECONDS + $3)) commit="${4:-$sha}"
  local status conclusion out pause
  while :; do
    if ! out=$(gh_retry run list --repo "$repo" --workflow "$wf" --commit "$commit" \
        --event "$event" --limit 1 --json status,conclusion \
        --jq '.[0] // {} | "\(.status // "none") \(.conclusion // "none")"'); then
      echo "::error::could not read runs for $wf; not releasing"
      exit 1
    fi
    read -r status conclusion <<< "$out" || true
    if [ "$status" = "completed" ]; then
      break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::$label did not finish for $commit (last status: $status)"
      exit 1
    fi
    echo "$label status for $commit: $status; waiting"
    pause="${GATE_POLL:-20}"
    # Do not sleep past the deadline: the poll after it would only restate a
    # deadline already blown (#617).
    if [ "$pause" -gt $((deadline - SECONDS)) ]; then
      pause=$((deadline - SECONDS))
    fi
    if [ "$pause" -gt 0 ]; then
      sleep "$pause"
    fi
  done
  if [ "$conclusion" != "success" ]; then
    echo "::error::$label concluded '$conclusion' for $commit; not releasing"
    exit 1
  fi
  echo "$label: success"
}

# smoke_applies: 0 when some changed file falls outside blender-smoke.yml's
# paths-ignore ("**.md", "docs/**", "assets/**", the two plugin manifest dirs,
# "live-session/**", ".github/ISSUE_TEMPLATE/**"; tests/test_release_gate.py
# checks the two lists agree). Unreadable file lists count
# as "applies" so the gate fails toward waiting, not toward skipping. So do
# lists of 300 or more: the compare and commit APIs return at most 300 files,
# in path order, so a big docs/gallery regeneration can hide the code change
# that follows it alphabetically (#365).
smoke_applies() {
  local files
  if [ -n "${BEFORE:-}" ] && [ "${BEFORE}" != "0000000000000000000000000000000000000000" ]; then
    files=$(gh_retry api "repos/$repo/compare/$BEFORE...$sha" --jq '.files[].filename') || return 0
  else
    files=$(gh_retry api "repos/$repo/commits/$sha" --jq '.files[].filename') || return 0
  fi
  [ -n "$files" ] || return 0
  [ "$(printf '%s\n' "$files" | wc -l)" -lt 300 ] || return 0
  while IFS= read -r f; do
    case "$f" in
      *.md|docs/*|assets/*|.claude-plugin/*|.cursor-plugin/*|live-session/*|.github/ISSUE_TEMPLATE/*) ;;
      *) return 0 ;;
    esac
  done <<< "$files"
  return 1
}

# content_smoke_applies: 0 when some changed file matches content-smoke.yml's
# positive `paths` filter (skills, snippets, the content runner and every local
# module it imports). Same fail-toward-waiting rules as smoke_applies.
content_smoke_applies() {
  local files
  if [ -n "${BEFORE:-}" ] && [ "${BEFORE}" != "0000000000000000000000000000000000000000" ]; then
    files=$(gh_retry api "repos/$repo/compare/$BEFORE...$sha" --jq '.files[].filename') || return 0
  else
    files=$(gh_retry api "repos/$repo/commits/$sha" --jq '.files[].filename') || return 0
  fi
  [ -n "$files" ] || return 0
  [ "$(printf '%s\n' "$files" | wc -l)" -lt 300 ] || return 0
  while IFS= read -r f; do
    case "$f" in
      skills/*|snippets/*|tests/smoke/run_content.py|tests/smoke/protocol.py|tests/smoke/snippet_checks.py|.github/workflows/content-smoke.yml) return 0 ;;
    esac
  done <<< "$files"
  return 1
}

# earlier_green WORKFLOW_FILE LABEL TIMEOUT: rule 4. Walk the commits of
# RANGE_BASE..$sha newest first, skipping $sha, and require the first one that
# has a push run of the workflow to be green. That run tested the tree every
# later push left alone as far as this workflow is concerned (each of them
# changed only paths the workflow ignores, or it would have a run itself). No
# run in the range means nothing in it was the workflow's to test. An
# unreadable range fails closed.
earlier_green() {
  local wf="$1" label="$2" timeout="$3" commits c status
  [ -n "${RANGE_BASE:-}" ] || return 0
  if ! commits=$(gh_retry api "repos/$repo/compare/$RANGE_BASE...$sha" \
      --jq '[.commits[].sha] | reverse | .[]'); then
    echo "::error::could not list the commits in $RANGE_BASE..$sha; not releasing"
    exit 1
  fi
  while IFS= read -r c; do
    if [ -z "$c" ] || [ "$c" = "$sha" ]; then
      continue
    fi
    if ! status=$(gh_retry run list --repo "$repo" --workflow "$wf" --commit "$c" \
        --event "$event" --limit 1 --json status --jq '.[0].status // "none"'); then
      echo "::error::could not read runs for $wf; not releasing"
      exit 1
    fi
    if [ "$status" != "none" ]; then
      wait_green "$wf" "$label (earlier push, unreleased)" "$timeout" "$c"
      return 0
    fi
  done <<< "$commits"
  echo "$label: no earlier run in ${RANGE_BASE}..$sha"
}

wait_green validate.yml Validate "${GATE_TIMEOUT:-1500}"

if ! pr=$(gh_retry api "repos/$repo/commits/$sha/pulls" --jq '.[0].number // empty'); then
  echo "::error::could not read the pull requests for $sha; not releasing"
  exit 1
fi
if [ -z "$pr" ]; then
  if smoke_applies; then
    wait_green blender-smoke.yml "Blender Smoke" "${SMOKE_TIMEOUT:-5400}"
  else
    echo "Direct push changed only smoke-ignored paths; Validate alone gates this release"
    earlier_green blender-smoke.yml "Blender Smoke" "${SMOKE_TIMEOUT:-5400}"
  fi
  if content_smoke_applies; then
    wait_green content-smoke.yml "Content Smoke" "${CONTENT_TIMEOUT:-2700}"
  else
    earlier_green content-smoke.yml "Content Smoke" "${CONTENT_TIMEOUT:-2700}"
  fi
  exit 0
fi

# gh exits non-zero while checks are pending or failing even with --json, so
# judge the output, not the exit status. One call yields "<count>:<bad>", where
# <bad> lists every check that did not pass or skip. A read that produces no
# such shape (rate limit, 5xx, network) is retried: pending or failing checks
# still print the shape on the first attempt, so a retry only ever costs time
# on a genuine failure. Anything unreadable after the attempts fail closed.
checks_retry() {
  local attempts="${GATE_RETRIES:-3}" pause="${GATE_RETRY_SLEEP:-2}" i=1 out
  case "$attempts" in
    ''|*[!0-9]*|0) attempts=1 ;;
  esac
  while :; do
    out=$(gh pr checks "$pr" --repo "$repo" --json name,bucket \
      --jq '"\(length):" + ([.[] | select(.bucket != "pass" and .bucket != "skipping") | "\(.name)=\(.bucket)"] | join(", "))' \
      2>/dev/null) || true
    case "$out" in
      *:*) printf '%s\n' "$out"; return 0 ;;
    esac
    if [ "$i" -ge "$attempts" ]; then
      return 1
    fi
    echo "gh pr checks #$pr unreadable; attempt $i/$attempts" >&2
    sleep "$pause"
    i=$((i + 1))
  done
}

if ! out=$(checks_retry); then
  echo "::error::could not read checks for PR #$pr; not releasing"
  exit 1
fi
count=${out%%:*}
bad=${out#*:}
case "$count" in
  ''|*[!0-9]*|0)
    echo "::error::could not read checks for PR #$pr; not releasing"
    exit 1
    ;;
esac
if [ -n "$bad" ]; then
  echo "::error::PR #$pr has checks that did not pass: $bad; not releasing"
  exit 1
fi
echo "PR #$pr: $count checks passed or were skipped"

# Rule 4 holds for a PR merge too (#592): the PR's checks tested the PR, not
# the earlier unreleased commits in RANGE_BASE..$sha.
earlier_green blender-smoke.yml "Blender Smoke" "${SMOKE_TIMEOUT:-5400}"
earlier_green content-smoke.yml "Content Smoke" "${CONTENT_TIMEOUT:-2700}"
