#!/usr/bin/env bash
# pr-diff-id.sh <sha>: prints an id of the PR's own changes as of commit <sha>, or nothing when it can't tell.
# Two commits of a PR get the same id when their diffs against the base branch (from the merge base, as on the
# PR's "Files changed" tab) change the same lines the same way. So when main is merged into the PR
# (.github/workflows/pr-update.yml) and nothing in the PR's own changes moves, the id stays the same, and a
# review of the older commit still covers the newer one (ai-review-gate.sh, codex-backup-review.sh,
# claude-backup-review.sh). Line numbers and the "index" lines don't count; the lines around each change do,
# so a main change right next to the PR's lines gives a new id (and a new review).
# Env: GH_TOKEN REPO PR, optional BASE_REF (default: the PR's base branch). Needs gh, jq and git.
# REVIEW_REUSE=off: prints nothing, so nothing is ever reused.
set -uo pipefail
sha="${1:-}"
[ -n "$sha" ] && [ "${REVIEW_REUSE:-on}" != off ] || exit 0
base="${BASE_REF:-}"
[ -n "$base" ] || base=$(gh api "repos/$REPO/pulls/$PR" --jq '.base.ref // ""' 2>/dev/null) || base=""
[ -n "$base" ] || exit 0
diff=$(gh api -H "Accept: application/vnd.github.diff" "repos/$REPO/compare/$base...$sha" 2>/dev/null) || exit 0
[ -n "$diff" ] || exit 0
id=$(printf '%s\n' "$diff" | git patch-id --stable 2>/dev/null | awk 'NR == 1 {print $1}')
# a diff with no changed lines gives git's all-zero id: no id, not a match
[[ "$id" =~ ^[0-9a-f]{40}$ ]] && [[ "$id" =~ [1-9a-f] ]] && printf '%s\n' "$id"
exit 0
