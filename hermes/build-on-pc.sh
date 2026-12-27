#!/usr/bin/env bash
# Build Hermes's tool server image on the PC and load it into its minikube, for when GitHub's runners
# can't (hermes-image failed on main with "image was NOT built"). Run on the Pi as yourself, no sudo:
#   bash hermes/build-on-pc.sh [commit]     default: the newest commit on main that changed hermes/ssh-mcp
# The tests run inside the new image first. It changes nothing that runs: a merged PR makes it live.
# The PC's SSH name: HERMES_PC_SSH (default omarchy); your key must already be accepted there.
set -euo pipefail

die() { echo "✘ $*" >&2; exit 1; }
[[ $# -le 1 ]] || die "usage: bash hermes/build-on-pc.sh [commit]"
[[ $# -eq 0 || "$1" =~ ^[0-9a-f]{7,40}$ ]] || die "not a commit id (7 to 40 of 0-9 a-f): '$1'"

HOST="${HERMES_PC_SSH:-omarchy}"
MANIFEST=hermes/manifests/02-ssh-mcp.yaml
cd "$(dirname "${BASH_SOURCE[0]}")/.."

git fetch -q origin main || die "couldn't get the newest main from GitHub"
if [[ $# -eq 1 ]]; then
  commit=$(git rev-parse -q --verify "$1^{commit}") || die "no such commit: $1"
  git merge-base --is-ancestor "$commit" origin/main || die "$1 isn't on main: merge it first"
else
  # first-parent: the merge itself, so the tag is the one hermes-image would have used
  commit=$(git log -1 --first-parent --format=%H origin/main -- hermes/ssh-mcp)
  [[ -n "$commit" ]] || die "no commit on main touches hermes/ssh-mcp"
fi
sha7=${commit:0:7}

lines=$(git show "origin/main:$MANIFEST" | grep -nE '^ *(- +)?image: *docker\.io/[a-z0-9_-]+/hermes-ssh-mcp:[A-Za-z0-9_.-]+') \
  || die "no hermes-ssh-mcp image line in $MANIFEST"
image=$(sed -nE '1s#.*(docker\.io/[a-z0-9_-]+/hermes-ssh-mcp):.*#\1#p' <<<"$lines")
tag="$image:sha-$sha7"
dir=".cache/hermes-build-$sha7"   # in the PC user's home

pc() { ssh -o BatchMode=yes -o ConnectTimeout=10 -- "$HOST" "$@"; }

next_step() {
  if ! grep -vqE ":sha-$sha7([^0-9a-zA-Z]|\$)" <<<"$lines"; then
    echo "$MANIFEST on main already names this image; Argo CD runs it."; return
  fi
  echo "The image is loaded, not live: Hermes still runs the one $MANIFEST names."
  echo "To make it live, merge a PR that changes these image lines in $MANIFEST:"
  sed -nE "s#^([0-9]+):.*(docker\.io/\S+):(\S+).*#  line \1:  \2:\3 -> sha-$sha7#p" <<<"$lines"
}

pc true || die "can't reach the PC ($HOST) over SSH: is it on, in Linux, and does it accept your key?"

rc=0
pc bash -s -- "$tag" <<'REMOTE' || rc=$?
{ PATH="$HOME/.local/bin:$PATH"
  docker info >/dev/null || { echo "✘ docker doesn't work on the PC" >&2; exit 1; }
  command -v minikube >/dev/null || { echo "✘ minikube isn't installed on the PC" >&2; exit 1; }
  images=$(minikube image ls) || { echo "✘ minikube doesn't answer on the PC: is it started?" >&2; exit 1; }
  ! grep -qxF -- "$1" <<<"$images" || exit 10
} </dev/null
REMOTE
if [[ $rc -eq 10 ]]; then
  echo "✔ $tag is already in the PC's minikube; nothing to build."
  next_step; exit 0
fi
[[ $rc -eq 0 ]] || die "nothing was built"

trap 'pc "rm -rf \"\$HOME/$dir\"" || echo "⚠ couldn'\''t remove ~/$dir on the PC" >&2' EXIT
echo "→ copying commit $sha7 to the PC"
git archive "$commit" | pc "umask 022; rm -rf \"\$HOME/$dir\"; mkdir -p \"\$HOME/$dir\" && tar -x -C \"\$HOME/$dir\"" \
  || die "couldn't copy the repo to the PC; nothing was built"

pc bash -s -- "$tag" "$dir" <<'REMOTE' || die "$tag is NOT ready; Hermes still runs the old image"
{ PATH="$HOME/.local/bin:$PATH"; tag=$1; dir="$HOME/$2"
  fail() { echo "✘ $*" >&2; exit 1; }
  echo "→ building $tag"
  docker build --pull -t "$tag" "$dir/hermes/ssh-mcp" || fail "the build failed"
  echo "→ running the tool server's tests inside the new image"
  # the whole repo: some tests read files outside hermes/ssh-mcp
  docker run --rm -v "$dir:/repo:ro" -w /repo/hermes/ssh-mcp "$tag" python -m unittest discover -s tests \
    || fail "the tests failed inside the new image, so it wasn't loaded"
  echo "→ loading it into minikube"
  minikube image load "$tag" || fail "minikube couldn't load the image"
  images=$(minikube image ls) || fail "minikube doesn't answer"
  grep -qxF -- "$tag" <<<"$images" || fail "minikube doesn't list the image after the load"
} </dev/null
REMOTE

echo "✔ $tag is built, tested and in the PC's minikube."
next_step
