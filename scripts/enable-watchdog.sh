#!/bin/sh
# Enable the Raspberry Pi hardware watchdog through systemd, so a hung Pi
# reboots itself (see issue #136). Run as root (sudo); idempotent.
#
# Writes /etc/systemd/system.conf.d/watchdog.conf and re-executes systemd; no
# reboot is needed. systemd then pets /dev/watchdog every few seconds; if the
# kernel or systemd hangs, the SoC resets the Pi after RuntimeWatchdogSec.
# A brown-out from a weak power supply is not a hang and is not fixed by this.
#
# Test override (environment): WATCHDOG_DEV, WATCHDOG_CONF_DIR, WATCHDOG_NO_REEXEC=1.

set -eu

dev=${WATCHDOG_DEV:-/dev/watchdog}
conf_dir=${WATCHDOG_CONF_DIR:-/etc/systemd/system.conf.d}
conf="$conf_dir/watchdog.conf"

if [ ! -e "$dev" ]; then
    echo "enable-watchdog: WARNING: $dev not found, nothing changed" >&2
    exit 0
fi

want='[Manager]
RuntimeWatchdogSec=15
ShutdownWatchdogSec=2min'

if [ -f "$conf" ] && [ "$(cat "$conf")" = "$want" ]; then
    echo "enable-watchdog: already configured in $conf"
    exit 0
fi

mkdir -p "$conf_dir"
tmp=$(mktemp "$conf_dir/.watchdog.XXXXXX")
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "$want" >"$tmp"
chmod 644 "$tmp"
mv -f "$tmp" "$conf"
trap - EXIT

if [ "${WATCHDOG_NO_REEXEC:-0}" != 1 ]; then
    systemctl daemon-reexec
fi
echo "enable-watchdog: enabled in $conf"
