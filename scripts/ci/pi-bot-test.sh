#!/usr/bin/env bash
# Runs on the Pi's self-hosted runner (bot-pi-test.yml): the bot's tests with the same Python
# and library versions as the live bot (copied by install-pi-runner.sh). Never touches the live bot.
set -euo pipefail
CFG=/etc/gsbot-ci
REQ="$CFG/bot-requirements.txt"
VENV="$HOME/gsbot-test-venv"
[[ -f "$REQ" ]] || { echo "::error::$REQ missing; run: sudo bash scripts/ci/install-pi-runner.sh --refresh"; exit 1; }
# the bot's own interpreter version (major.minor), e.g. python3.13
BOTVER=$(cat "$CFG/bot-python-version" 2>/dev/null || true)
PY=python${BOTVER%.*}
command -v "$PY" >/dev/null || { echo "::error::the bot runs Python $BOTVER but $PY isn't installed on the Pi"; exit 1; }
want=$( { cat "$REQ"; echo "$BOTVER"; } | sha256sum | cut -c1-16)
if [[ ! -x "$VENV/bin/python" || "$(cat "$VENV/.req" 2>/dev/null)" != "$want" ]]; then
  echo "▸ building the test venv with $PY (bot's Python or library versions changed, or first run)"
  rm -rf "$VENV"; "$PY" -m venv "$VENV"
  "$VENV/bin/pip" install -q --disable-pip-version-check -r "$REQ"
  echo "$want" > "$VENV/.req"
fi
echo "▸ Python $("$VENV/bin/python" -c 'import sys; print(sys.version.split()[0])') (bot: ${BOTVER:-?}), $(wc -l < "$REQ") libraries"
cd scripts/gsbot
# dummy settings only: the real .env never reaches the runner
export TELEGRAM_BOT_TOKEN=123456:ci-only-dummy TELEGRAM_ALLOWED_USER_ID=1
"$VENV/bin/python" -m py_compile *.py && echo "✔ all $(ls *.py | wc -l) modules compile"
for f in *.sh; do bash -n "$f"; done && echo "✔ shell scripts parse"
"$VENV/bin/python" -m unittest discover -s tests -v
