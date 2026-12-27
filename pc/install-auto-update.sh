#!/usr/bin/env bash
# ==============================================================================
#  install-auto-update.sh: run pc/auto-update.sh every 5 minutes and after boot, on this OS
#
#  Once on Omarchy and once inside WSL on Windows (each has its own copy of the repo), as your
#  normal user, from the repo folder:
#      bash pc/install-auto-update.sh                 install / re-install (safe to re-run)
#      bash pc/install-auto-update.sh --every 10      check every 10 minutes instead (1-1440)
#      bash pc/install-auto-update.sh --add ~/other   update another repo too (its default branch)
#      bash pc/install-auto-update.sh --drop ~/other  stop updating it
#      bash pc/install-auto-update.sh --list          the repos it updates
#      bash pc/install-auto-update.sh --remove        undo (the repos stay as they are)
#  (--refresh rewrites the units only; auto-update.sh uses it when this file changes.)
#
#  Writes two systemd user units, pc-auto-update.service + .timer, in ~/.config/systemd/user. No root
#  service: the updates run as you, with your git access. Needs systemd (inside WSL: hermes/wsl/setup.sh
#  turns it on) and "linger" so it runs without a login, which the Hermes installers already set; if
#  not, it's turned on here (asks for your sudo password once).
# ==============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(git -C "$DIR/.." rev-parse --show-toplevel 2>/dev/null || (cd "$DIR/.." && pwd))"
UNIT=pc-auto-update
UDIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
CONF="${PC_AUTO_UPDATE_CONF:-${XDG_CONFIG_HOME:-$HOME/.config}/pc-auto-update}"
LIST="$CONF/repos"
EVERY_FILE="$CONF/every-minutes"

ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }

[[ $EUID -ne 0 ]] || die "Run it as your normal user, without sudo: bash pc/install-auto-update.sh"

MODE=install EVERY="" ARG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --every) EVERY="${2:-}"; shift ;;
    --add|--drop) MODE="${1#--}"; ARG="${2:-}"; shift ;;
    --list|--remove|--refresh) MODE="${1#--}" ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (see: bash $0 --help)" ;;
  esac
  shift
done

abs() { (cd "${1/#\~/$HOME}" 2>/dev/null && pwd) || return 1; }

case "$MODE" in
  list)
    echo "$REPO (this repo, always)"
    [[ -f "$LIST" ]] && grep -vE '^[[:space:]]*(#|$)' "$LIST" || true
    exit 0 ;;
  add)
    [[ -n "$ARG" ]] || die "which folder? bash $0 --add ~/some/repo"
    p=$(abs "$ARG") || die "no folder $ARG"
    top=$(git -C "$p" rev-parse --show-toplevel 2>/dev/null) || die "$p isn't a git repo"
    git -C "$top" rev-parse -q --abbrev-ref '@{u}' >/dev/null 2>&1 \
      || echo "⚠ its current branch tracks nothing: it's left alone until you check out the default branch"
    if ! GIT_TERMINAL_PROMPT=0 timeout 60 git -C "$top" fetch --quiet --dry-run 2>/dev/null; then
      echo "⚠ git fetch there needs a password or fails now: it will be reported until that's fixed"
    fi
    mkdir -p "$CONF"
    if [[ "$top" == "$REPO" ]] || grep -qxF "$top" "$LIST" 2>/dev/null; then ok "already updated: $top"
    else echo "$top" >> "$LIST"; ok "added: $top"; fi
    exit 0 ;;
  drop)
    [[ -n "$ARG" ]] || die "which folder? bash $0 --drop ~/some/repo"
    # the same form --add saved: the repo's top folder, no trailing slash
    p=$(abs "$ARG") || p="${ARG%/}"
    t=$(git -C "$p" rev-parse --show-toplevel 2>/dev/null) && p="$t"
    grep -qxF "$p" "$LIST" 2>/dev/null || die "$p isn't in the list (see: bash $0 --list)"
    grep -vxF "$p" "$LIST" > "$LIST.new" || true
    mv -f "$LIST.new" "$LIST"
    ok "no longer updated: $p"
    exit 0 ;;
  remove)
    systemctl --user disable --now "$UNIT.timer" 2>/dev/null || true
    systemctl --user stop "$UNIT.service" 2>/dev/null || true
    rm -f "$UDIR/$UNIT.service" "$UDIR/$UNIT.timer"
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user reset-failed "$UNIT.service" 2>/dev/null || true
    ok "auto-update removed (your list in $CONF is kept; delete it if you like)"
    exit 0 ;;
esac

# --refresh only rewrites a timer that's there: it never turns updates on for a PC that hasn't (or has removed) them
[[ "$MODE" == refresh && ! -f "$UDIR/$UNIT.timer" ]] && exit 0

# --every: saved, so a --refresh later keeps it
if [[ -n "$EVERY" ]]; then
  [[ "$EVERY" =~ ^[0-9]+$ && "$EVERY" -ge 1 && "$EVERY" -le 1440 ]] || die "--every takes minutes, 1-1440"
  mkdir -p "$CONF"; echo "$EVERY" > "$EVERY_FILE"
fi
EVERY=$(cat "$EVERY_FILE" 2>/dev/null || echo 5)
[[ "$EVERY" =~ ^[0-9]+$ && "$EVERY" -ge 1 ]] || EVERY=5

systemctl --user show-environment >/dev/null 2>&1 \
  || die "systemd's user manager isn't running here. Inside WSL: [boot] systemd=true in /etc/wsl.conf (hermes/wsl/setup.sh sets it), then wsl --shutdown from Windows."

mkdir -p "$UDIR"
cat > "$UDIR/$UNIT.service" <<EOF
[Unit]
Description=Keep this PC's git repos up to date (pc/auto-update.sh)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash $REPO/pc/auto-update.sh
# a check is mostly waiting on git: keep it out of the way
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=15min
EOF
cat > "$UDIR/$UNIT.timer" <<EOF
[Unit]
Description=Check GitHub for repo updates every $EVERY min (pc/auto-update.sh)

[Timer]
OnBootSec=2min
OnUnitActiveSec=${EVERY}min
RandomizedDelaySec=30
Unit=$UNIT.service

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now "$UNIT.timer" >/dev/null 2>&1 || systemctl --user enable --now "$UNIT.timer"
[[ "$MODE" == refresh ]] && exit 0

# Without linger, user units stop at logout and don't start at boot until you log in.
if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]]; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER" \
    || echo "⚠ couldn't turn on linger: it only runs while you're logged in (sudo loginctl enable-linger $USER)"
fi

# The updates fetch without a prompt: check that works now, so a missing login shows up here.
if ! GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes" timeout 60 git -C "$REPO" fetch --quiet --dry-run 2>/tmp/pcau.err; then
  echo "⚠ git can't fetch $REPO without a password yet:"
  sed 's/^/    /' /tmp/pcau.err
  echo "  Fix it once (for example: gh auth login, then gh auth setup-git), and the next check picks it up."
fi
rm -f /tmp/pcau.err

ok "auto-update on: every $EVERY min and 2 min after boot ($UNIT.timer)"
echo "  Updates: $REPO and the repos in $LIST (bash $0 --add <folder>)"
echo "  First check now:"
systemctl --user start "$UNIT.service" || true
bash "$REPO/pc/auto-update.sh" --status | sed 's/^/    /'
echo
echo "  Logs: journalctl --user -u $UNIT -n 50     What it did: bash pc/auto-update.sh --status"
echo "  Telegram (optional): TELEGRAM_BOT_TOKEN= and TELEGRAM_CHAT_ID= in $CONF/env (chmod 600)"
