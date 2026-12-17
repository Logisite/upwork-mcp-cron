#!/usr/bin/env bash
# Cron safety net: fires every minute and restarts the loop if it died.
# The crontab line itself is owned by `upcron start` / `stop`. This script
# only ensures the loop is alive and does NOT touch the schedule, so a
# deliberate `stop` stays stopped.
#
# The command is resolved at runtime, so this same file works on any machine
# (installed copy, uv tool/pipx install, or a source checkout).
set -u
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
for cand in \
  "${UPWORK_CRON_BIN:-}" \
  "$HOME/.local/bin/upwork-cron" \
  "$here/.venv/bin/upwork-cron" \
  "$here/venv/bin/upwork-cron"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    exec "$cand" ensure
  fi
done
if command -v upwork-cron >/dev/null 2>&1; then
  exec upwork-cron ensure
fi
if [ -x "$here/.venv/bin/python" ]; then
  exec "$here/.venv/bin/python" -m upwork_cron ensure
fi
exec python3 -m upwork_cron ensure
