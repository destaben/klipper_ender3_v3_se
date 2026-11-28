#!/bin/sh
# Write Raspberry Pi health metrics for node-exporter's textfile collector.
#
# Usage: scripts/rpi-metrics.sh <textfile-dir>
# Writes <textfile-dir>/rpi.prom atomically (temp file + rename), so the
# collector never reads a half-written file. Run it from a user crontab
# (setup_services.sh installs the line). The Pi shares one USB/SDIO bus, so
# this makes at most two vcgencmd calls per run (get_throttled, measure_volts)
# when the sysfs files exist;
# temperature, ARM clock and Wi-Fi come from sysfs and /proc. vcgencmd is
# used for temperature and clock only if the sysfs file is missing.
#
# USB serial errors (ch341-uart "urb stopped: -32" and "now disconnected") come
# from the kernel journal: at most one journalctl call per run, which prints only
# the lines after the cursor saved in <textfile-dir>/.rpi-usb-errors.state (the
# first run reads the retained kernel journal once). Counts, newest timestamps and
# the cursor live in that one hidden file, replaced atomically, so they cannot get
# out of step. journalctl must be able to see system messages: the user needs root,
# adm or systemd-journal membership, otherwise the USB metrics are omitted.
#
# A metric whose source is unavailable is left out instead of reported as 0.
#
# Test overrides (environment): RPI_THERMAL_FILE, RPI_CPUFREQ_FILE,
# RPI_WIRELESS_FILE, RPI_WIFI_IFACE, RPI_JOURNALCTL.

set -eu

dir=${1:-}
if [ -z "$dir" ] || [ ! -d "$dir" ]; then
    echo "usage: $0 <existing textfile-dir>" >&2
    exit 2
fi

thermal_file=${RPI_THERMAL_FILE:-/sys/class/thermal/thermal_zone0/temp}
cpufreq_file=${RPI_CPUFREQ_FILE:-/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq}
wireless_file=${RPI_WIRELESS_FILE:-/proc/net/wireless}
iface=${RPI_WIFI_IFACE:-wlan0}
case $iface in
    ''|*[!A-Za-z0-9_.-]*) iface="" ;; # unsafe as a label value: skip Wi-Fi
esac

have_vcgencmd=0
if command -v vcgencmd >/dev/null 2>&1; then
    have_vcgencmd=1
fi

# --- USB serial errors -------------------------------------------------------
# State file fields (one "key=value" per line): urb_stopped, disconnect (counts),
# urb_stopped_last, disconnect_last (newest timestamps, optional) and cursor
# (journal position after the last line counted, optional).
journalctl_bin=${RPI_JOURNALCTL:-journalctl}
usb_state="$dir/.rpi-usb-errors.state"
usb_lock="$dir/.rpi-usb-errors.lock"
usb_tmp_cursor=""
usb_tmp_out=""
usb_tmp_state=""
usb_ok=0
usb_urb=0
usb_disc=0
usb_urb_last=""
usb_disc_last=""
usb_cursor=""

usb_reset() {
    usb_urb=0 usb_disc=0 usb_urb_last="" usb_disc_last="" usb_cursor=""
}

# A journal cursor is "s=...;i=...;..." on one line.
usb_valid_cursor() {
    case $1 in
        s=*) case $1 in *[[:space:]]*) return 1 ;; esac ;;
        *) return 1 ;;
    esac
}

# Loads the state file into usb_*. Returns 1 if it exists but does not parse.
usb_load_state() {
    usb_reset
    [ -e "$usb_state" ] || return 0
    [ -f "$usb_state" ] && [ -r "$usb_state" ] || return 1
    have_urb=0
    have_disc=0
    while IFS= read -r line || [ -n "$line" ]; do
        case $line in
            urb_stopped=*)
                v=${line#urb_stopped=}
                case $v in ''|*[!0-9]*) return 1 ;; esac
                usb_urb=$v have_urb=1
                ;;
            disconnect=*)
                v=${line#disconnect=}
                case $v in ''|*[!0-9]*) return 1 ;; esac
                usb_disc=$v have_disc=1
                ;;
            urb_stopped_last=*)
                v=${line#urb_stopped_last=}
                case $v in ''|*[!0-9.]*|.|*.*.*) return 1 ;; esac
                usb_urb_last=$v
                ;;
            disconnect_last=*)
                v=${line#disconnect_last=}
                case $v in ''|*[!0-9.]*|.|*.*.*) return 1 ;; esac
                usb_disc_last=$v
                ;;
            cursor=*)
                v=${line#cursor=}
                usb_valid_cursor "$v" || return 1
                usb_cursor=$v
                ;;
            *) return 1 ;;
        esac
    done <"$usb_state" || return 1
    [ "$have_urb" -eq 1 ] && [ "$have_disc" -eq 1 ]
}

# Counts the journal lines printed since the saved cursor and writes the state
# file in one rename. Returns 1 if the source is unavailable; the state file is
# then left untouched, so the lines are counted by the next run that can read them.
usb_collect() {
    command -v "$journalctl_bin" >/dev/null 2>&1 || return 1
    # Overlapping runs would race on the state file: a run that finds the lock busy skips USB.
    if command -v flock >/dev/null 2>&1; then
        exec 9>"$usb_lock" || return 1
        flock -n 9 || return 1
    fi
    if ! usb_load_state; then
        echo "rpi-metrics: WARNING: discarding corrupt USB state file $usb_state" >&2
        usb_reset
    fi
    usb_tmp_cursor=$(mktemp "$dir/.rpi-usb-cursor.XXXXXX") || return 1
    usb_tmp_out=$(mktemp "$dir/.rpi-usb-journal.XXXXXX") || return 1
    usb_tmp_state=$(mktemp "$dir/.rpi-usb-state.XXXXXX") || return 1

    # journalctl reads and rewrites its --cursor-file itself, so it gets a temp copy.
    # Without a saved cursor the file must not exist: journalctl creates it.
    if [ -n "$usb_cursor" ]; then
        printf '%s\n' "$usb_cursor" >"$usb_tmp_cursor" || return 1
    else
        rm -f "$usb_tmp_cursor" || return 1
    fi
    # _TRANSPORT=kernel, not -k: -k implies the current boot only, which would drop the
    # lines written just before a reboot (and one line of the new boot).
    # LC_ALL=C keeps the "not seeing messages" hint below in English.
    LC_ALL=C "$journalctl_bin" _TRANSPORT=kernel --no-pager -o short-unix --cursor-file="$usb_tmp_cursor" \
        >"$usb_tmp_out" 2>&1 || return 1
    # Without access to the system journal journalctl prints a hint and may still exit 0.
    if grep -q 'not seeing messages' "$usb_tmp_out"; then
        return 1
    fi

    new_cursor=$usb_cursor
    if [ -s "$usb_tmp_cursor" ]; then
        new_cursor=$(cat "$usb_tmp_cursor") || return 1
        usb_valid_cursor "$new_cursor" || return 1
    fi

    # Journal order is time order, so the last matching line is the newest.
    counts=$(LC_ALL=C awk '
        index($0, "ch341-uart") && index($0, "urb stopped: -32") {
            urb++
            if ($1 ~ /^[0-9]+(\.[0-9]+)?$/) urb_ts = $1
            next
        }
        index($0, "ch341-uart") && index($0, "now disconnected from") {
            disc++
            if ($1 ~ /^[0-9]+(\.[0-9]+)?$/) disc_ts = $1
            next
        }
        END {
            printf "%d %d %s %s\n", urb, disc, (urb_ts == "" ? "-" : urb_ts), (disc_ts == "" ? "-" : disc_ts)
        }
    ' "$usb_tmp_out") || return 1
    read -r n_urb n_disc n_urb_ts n_disc_ts <<EOF
$counts
EOF

    usb_urb=$((usb_urb + n_urb))
    usb_disc=$((usb_disc + n_disc))
    if [ "$n_urb_ts" != - ]; then usb_urb_last=$n_urb_ts; fi
    if [ "$n_disc_ts" != - ]; then usb_disc_last=$n_disc_ts; fi

    state="urb_stopped=$usb_urb
disconnect=$usb_disc"
    if [ -n "$usb_urb_last" ]; then state="$state
urb_stopped_last=$usb_urb_last"; fi
    if [ -n "$usb_disc_last" ]; then state="$state
disconnect_last=$usb_disc_last"; fi
    if [ -n "$new_cursor" ]; then state="$state
cursor=$new_cursor"; fi
    # One write with one checked status: a partial file (full disk) is never renamed in.
    cat >"$usb_tmp_state" <<STATE || return 1
$state
STATE
    mv -f "$usb_tmp_state" "$usb_state" || return 1
    usb_cursor=$new_cursor
    return 0
}

tmp=$(mktemp "$dir/.rpi.prom.XXXXXX")
trap 'rm -f "$tmp" "$usb_tmp_cursor" "$usb_tmp_out" "$usb_tmp_state"' EXIT
trap 'exit 1' INT TERM
# mktemp creates 0600; the collector runs as another user inside the container.
chmod 644 "$tmp"

usb_ok=0
if usb_collect; then
    usb_ok=1
fi

{
    # --- throttling bits (vcgencmd get_throttled -> "throttled=0x50005") ---
    if [ "$have_vcgencmd" -eq 1 ]; then
        raw=$(vcgencmd get_throttled 2>/dev/null || true)
        hex=${raw#throttled=}
        case $hex in
            0x*[!0-9a-fA-F]*|0x) ;;
            0x[0-9a-fA-F]*)
                bits=$((hex))
                echo "# HELP rpi_throttled_bitmask Raw vcgencmd get_throttled bitmask."
                echo "# TYPE rpi_throttled_bitmask gauge"
                echo "rpi_throttled_bitmask $bits"
                echo "# HELP rpi_throttled_flag 1 if the get_throttled flag is set."
                echo "# TYPE rpi_throttled_flag gauge"
                for entry in 0:under_voltage 1:arm_freq_capped 2:throttled 3:soft_temp_limit \
                    16:under_voltage_occurred 17:arm_freq_capped_occurred \
                    18:throttled_occurred 19:soft_temp_limit_occurred; do
                    bit=${entry%%:*}
                    name=${entry#*:}
                    echo "rpi_throttled_flag{flag=\"$name\"} $(((bits >> bit) & 1))"
                done
                ;;
        esac

        raw=$(vcgencmd measure_volts core 2>/dev/null || true)
        volts=${raw#volt=}
        volts=${volts%V}
        case $volts in
            ''|*[!0-9.]*|.|*.*.*) ;;
            *)
                echo "# HELP rpi_core_volts Core voltage in volts."
                echo "# TYPE rpi_core_volts gauge"
                echo "rpi_core_volts $volts"
                ;;
        esac
    fi

    # --- CPU temperature (millidegrees in sysfs, fallback vcgencmd) ---
    temp=""
    if [ -r "$thermal_file" ]; then
        milli=$(cat "$thermal_file" 2>/dev/null || true)
        case $milli in
            ''|*[!0-9]*) ;;
            *) temp=$(LC_ALL=C awk -v m="$milli" 'BEGIN { printf "%.1f", m / 1000 }') ;;
        esac
    elif [ "$have_vcgencmd" -eq 1 ]; then
        raw=$(vcgencmd measure_temp 2>/dev/null || true)
        temp=${raw#temp=}
        temp=${temp%\'C}
        case $temp in
            ''|*[!0-9.]*|.|*.*.*) temp="" ;;
        esac
    fi
    if [ -n "$temp" ]; then
        echo "# HELP rpi_cpu_temp_celsius SoC temperature in degrees Celsius."
        echo "# TYPE rpi_cpu_temp_celsius gauge"
        echo "rpi_cpu_temp_celsius $temp"
    fi

    # --- ARM clock (kHz in sysfs, fallback vcgencmd measure_clock arm) ---
    hz=""
    if [ -r "$cpufreq_file" ]; then
        khz=$(cat "$cpufreq_file" 2>/dev/null || true)
        case $khz in
            ''|*[!0-9]*) ;;
            *) hz=$((khz * 1000)) ;;
        esac
    elif [ "$have_vcgencmd" -eq 1 ]; then
        raw=$(vcgencmd measure_clock arm 2>/dev/null || true)
        hz=${raw#*=}
        case $hz in
            ''|*[!0-9]*) hz="" ;;
        esac
    fi
    if [ -n "$hz" ]; then
        echo "# HELP rpi_arm_clock_hz Current ARM core clock in hertz."
        echo "# TYPE rpi_arm_clock_hz gauge"
        echo "rpi_arm_clock_hz $hz"
    fi

    # --- Wi-Fi (/proc/net/wireless: iface: status link level noise ...) ---
    if [ -n "$iface" ] && [ -r "$wireless_file" ]; then
        line=$(LC_ALL=C awk -v i="$iface:" '$1 == i { print $3, $4; exit }' "$wireless_file" 2>/dev/null || true)
        if [ -n "$line" ]; then
            # Trailing dots mark the driver's "updated" flags: "60." -> 60.
            link=${line% *}
            link=${link%.}
            level=${line#* }
            level=${level%.}
            case $link in ''|*[!0-9-]*|-|*?-*) link="" ;; esac
            case $level in ''|*[!0-9-]*|-|*?-*) level="" ;; esac
            if [ -n "$level" ]; then
                echo "# HELP rpi_wifi_signal_dbm Wi-Fi signal level in dBm."
                echo "# TYPE rpi_wifi_signal_dbm gauge"
                echo "rpi_wifi_signal_dbm{interface=\"$iface\"} $level"
            fi
            if [ -n "$link" ]; then
                echo "# HELP rpi_wifi_link_quality Wi-Fi link quality as reported by the driver (usually 0-70)."
                echo "# TYPE rpi_wifi_link_quality gauge"
                echo "rpi_wifi_link_quality{interface=\"$iface\"} $link"
            fi
        fi
    fi

    # --- USB serial errors (omitted unless the journal could be read this run) ---
    if [ "$usb_ok" -eq 1 ]; then
        echo "# HELP rpi_usb_serial_errors_total Kernel ch341-uart USB serial errors counted from the journal (retained journal on the first run, then new lines only)."
        echo "# TYPE rpi_usb_serial_errors_total counter"
        echo "rpi_usb_serial_errors_total{type=\"urb_stopped\"} $usb_urb"
        echo "rpi_usb_serial_errors_total{type=\"disconnect\"} $usb_disc"
        if [ -n "$usb_urb_last$usb_disc_last" ]; then
            echo "# HELP rpi_usb_serial_error_last_timestamp_seconds Unix time of the newest counted USB serial error of each type; omitted if none was seen."
            echo "# TYPE rpi_usb_serial_error_last_timestamp_seconds gauge"
            if [ -n "$usb_urb_last" ]; then
                echo "rpi_usb_serial_error_last_timestamp_seconds{type=\"urb_stopped\"} $usb_urb_last"
            fi
            if [ -n "$usb_disc_last" ]; then
                echo "rpi_usb_serial_error_last_timestamp_seconds{type=\"disconnect\"} $usb_disc_last"
            fi
        fi
    fi

    echo "# HELP rpi_metrics_last_run_timestamp_seconds Unix time of the last rpi-metrics.sh run."
    echo "# TYPE rpi_metrics_last_run_timestamp_seconds gauge"
    echo "rpi_metrics_last_run_timestamp_seconds $(date +%s)"
} >"$tmp"

mv -f "$tmp" "$dir/rpi.prom"
rm -f "$usb_tmp_cursor" "$usb_tmp_out" "$usb_tmp_state"
trap - EXIT INT TERM
