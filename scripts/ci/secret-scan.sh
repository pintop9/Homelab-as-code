#!/usr/bin/env bash
# Look for passwords, tokens and keys in git, with gitleaks (rules: .gitleaks.toml).
# Found values are never printed: gitleaks runs with --redact.
#
#   bash scripts/ci/secret-scan.sh --pr BASE HEAD [MAX]   commits in BASE..HEAD, at most MAX (the Pi's "secrets" check)
#   bash scripts/ci/secret-scan.sh --tree           the files in the last commit (not git-ignored ones)
#   bash scripts/ci/secret-scan.sh --history        every commit on every branch (needs a full clone)
#
# Exit 0: nothing found. Exit 1: something found (file, line, commit and rule are listed).
# Gitleaks itself: GITLEAKS_BIN if set, else a pinned release downloaded once into
# ~/.cache/gitleaks-<version> and checked against its sha256.
set -euo pipefail

VERSION=8.28.0
declare -A SHA256=(
  [x64]=a65b5253807a68ac0cafa4414031fd740aeb55f54fb7e55f386acb52e6a840eb
  [arm64]=eff65261156100e5d94a6b3dec313d532fddfe19ae1590bf7a2b4f2699128356
)

die() { echo "secret-scan: $*" >&2; exit 2; }

cd "$(git rev-parse --show-toplevel)"

gitleaks_bin() {
  if [ -n "${GITLEAKS_BIN:-}" ]; then echo "$GITLEAKS_BIN"; return; fi
  local arch
  case "$(uname -m)" in
    x86_64|amd64) arch=x64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) die "no pinned gitleaks for $(uname -m); set GITLEAKS_BIN" ;;
  esac
  local dir="${XDG_CACHE_HOME:-$HOME/.cache}/gitleaks-$VERSION"
  if [ ! -x "$dir/gitleaks" ]; then
    # Download next to $dir, so the final mv is one rename on the same disk: two jobs
    # installing at once each rename a whole binary, and no one runs a half-copied file.
    mkdir -p "$dir"
    local tmp; tmp=$(mktemp -d "$dir/.download.XXXXXX")
    local tgz="gitleaks_${VERSION}_linux_${arch}.tar.gz"
    curl -fsSL --retry 3 -o "$tmp/$tgz" \
      "https://github.com/gitleaks/gitleaks/releases/download/v$VERSION/$tgz" >&2 \
      || die "download of gitleaks $VERSION failed"
    echo "${SHA256[$arch]}  $tmp/$tgz" | sha256sum -c --quiet - >&2 \
      || die "gitleaks download doesn't match its pinned sha256"
    tar xzf "$tmp/$tgz" -C "$tmp" gitleaks
    mv -f "$tmp/gitleaks" "$dir/gitleaks" && rm -rf "$tmp"
  fi
  echo "$dir/gitleaks"
}

mode=${1:-}
GL=$(gitleaks_bin)
common=(--config .gitleaks.toml --redact --verbose --no-banner --exit-code 1)

case "$mode" in
  --pr)
    # MAX (optional): the PR's own commit count. In a shallow clone the fork point can be cut
    # off, and then BASE..HEAD also reaches old main commits below it. Those are ancestors of
    # the PR's commits, so in --topo-order they come last and --max-count leaves them out.
    [ $# -eq 3 ] || [ $# -eq 4 ] || die "usage: --pr BASE HEAD [MAX]"
    git cat-file -e "$2^{commit}" 2>/dev/null || die "base commit $2 isn't in this clone (fetch more history)"
    range="$2..$3"
    if [ $# -eq 4 ]; then
      [[ "$4" =~ ^[1-9][0-9]*$ ]] || die "MAX must be a positive number, got '$4'"
      git merge-base "$2" "$3" >/dev/null 2>&1 ||
        echo "The fork point isn't in this clone: scanning only the newest $4 commit(s) of $range."
      range="--topo-order --max-count=$4 $range"
    fi
    n=$(git rev-list --count $range)
    echo "Scanning the $n commit(s) in this PR for secrets..."
    "$GL" git "${common[@]}" --log-opts="$range" .
    ;;
  --tree)
    echo "Scanning the files in the last commit for secrets..."
    # git archive: committed files only, so a local .env or other git-ignored file is never read
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    git archive HEAD | tar -x -C "$tmp"
    "$GL" dir "${common[@]}" "$tmp"
    ;;
  --history)
    [ "$(git rev-parse --is-shallow-repository)" = false ] || die "--history needs a full clone (this one is shallow)"
    echo "Scanning every commit on every branch for secrets..."
    "$GL" git "${common[@]}" --log-opts="--all" .
    ;;
  *) die "usage: secret-scan.sh --pr BASE HEAD | --tree | --history" ;;
esac
echo "No secrets found."
