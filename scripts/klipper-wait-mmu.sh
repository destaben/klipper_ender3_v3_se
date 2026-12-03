#!/bin/sh
# Startup wait for klipper: block until the MMU links exist, then exec the
# command given as arguments. See docs/virtual-mmu.md, "Startup gating of klipper".
set -u

LINK_DIR=${MMU_LINK_DIR_IN_CONTAINER:-/run/klipper}
WAIT=${MMU_LINKS_WAIT:-60}

case $WAIT in
  '' | *[!0-9]* | [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]*)
    # A typo in .env must not put klipper in a restart loop: warn and use the default.
    # Ten or more digits are refused too: `[` rejects numbers that large and the wait
    # would be skipped without a word.
    echo "klipper-wait-mmu: MMU_LINKS_WAIT must be a whole number of seconds (at most 9 digits), using 60" >&2
    WAIT=60
    ;;
esac
if [ $# -eq 0 ]; then
  echo "klipper-wait-mmu: no command to run" >&2
  exit 2
fi

# True when the links are in the state the mmu-fallback healthcheck accepts.
links_ready() {
  [ -e "$LINK_DIR/mmu_temp.cfg" ] && [ -L "$LINK_DIR/mmu" ] || return 1
  if [ -n "${PRINTER_MODE:-}" ] && [ "$PRINTER_MODE" != real ] &&
    [ ! -e "$LINK_DIR/print_latch" ]; then
    [ -e "$LINK_DIR/mmu" ] || return 1
  fi
  return 0
}

if [ ! -e "$LINK_DIR/.tracked-default" ] && [ "$WAIT" -gt 0 ]; then
  # Without this trap, a TERM sent to this PID 1 would be ignored.
  trap 'exit 143' TERM INT
  waited=0
  while ! links_ready; do
    if [ "$waited" -ge "$WAIT" ]; then
      echo "klipper: MMU links not ready after ${WAIT}s, starting anyway" >&2
      break
    fi
    waited=$((waited + 1))
    # Background + wait, so a signal is handled at once instead of after the sleep.
    sleep 1 & wait $!
  done
fi

trap - TERM INT
exec "$@"
