#!/usr/bin/env bash
# Runs ON the loader VM as root, started by `bash campaign/lane.sh autostop` (user 2026-12-04 23:15): powers the VM
# off once every given lane has finished. A guest power-off stops the instance as `lane.sh vm-stop` does (only the
# disk stays billed; `lane.sh vm-start` starts it again, and the enabled lanes resume and find every system DONE).
# A lane counts as running while its unit is active, activating (also between automatic restarts) or reloading.
# Power-off needs two quiet checks in a row; the first check comes after AUTOSTOP_DELAY_S (the lanes have started).
#   usage: autostop.sh <lane>...      env: AUTOSTOP_DELAY_S (900), AUTOSTOP_EVERY_S (300), AUTOSTOP_CMD (poweroff)
set -u
[ $# -ge 1 ] || { echo "usage: autostop.sh <lane>..." >&2; exit 2; }
units=()
for L in "$@"; do units+=("wl-lane@$L"); done
sleep "${AUTOSTOP_DELAY_S:-900}"
quiet=0
while :; do
  states="$(systemctl is-active "${units[@]}" 2>/dev/null || true)"
  if grep -Eq '^(active|activating|reloading)$' <<<"$states"; then quiet=0; else quiet=$((quiet + 1)); fi
  echo "$(date -u +%FT%TZ) ${units[*]}: $(tr '\n' ' ' <<<"$states")quiet=$quiet"
  [ "$quiet" -ge 2 ] && break
  sleep "${AUTOSTOP_EVERY_S:-300}"
done
echo "$(date -u +%FT%TZ) every lane finished: powering the VM off"
${AUTOSTOP_CMD:-systemctl poweroff}
