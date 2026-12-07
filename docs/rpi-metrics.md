# Raspberry Pi health metrics

`scripts/rpi-metrics.sh` writes Pi health metrics to `textfile/rpi.prom`,
which node-exporter's textfile collector serves at `/nodeexporter/metrics`.

| Metric | Source |
|---|---|
| `rpi_throttled_bitmask` | `vcgencmd get_throttled` (raw bitmask) |
| `rpi_throttled_flag{flag=...}` | same call; one gauge per bit: `under_voltage`, `arm_freq_capped`, `throttled`, `soft_temp_limit` and their `_occurred` (sticky since boot) variants |
| `rpi_core_volts` | `vcgencmd measure_volts core` |
| `rpi_cpu_temp_celsius` | `/sys/class/thermal/thermal_zone0/temp` (fallback `vcgencmd measure_temp`) |
| `rpi_arm_clock_hz` | cpufreq `scaling_cur_freq` (fallback `vcgencmd measure_clock arm`) |
| `rpi_wifi_signal_dbm`, `rpi_wifi_link_quality` | `/proc/net/wireless`, interface `wlan0` (override with `RPI_WIFI_IFACE`) |
| `rpi_usb_serial_errors_total{type="urb_stopped"}` | `journalctl _TRANSPORT=kernel`: new `ch341-uart` lines containing `urb stopped: -32`; counts kept in the state file |
| `rpi_usb_serial_errors_total{type="disconnect"}` | `journalctl _TRANSPORT=kernel`: new `ch341-uart` lines containing `now disconnected from` |
| `rpi_usb_serial_error_last_timestamp_seconds{type=...}` | Unix time of the newest counted line of that type; omitted until one is seen |
| `rpi_metrics_last_run_timestamp_seconds` | `date`; alert on staleness |

The Pi shares one USB/SDIO bus, so when `vcgencmd` is installed a run calls it at most
twice (`get_throttled`, `measure_volts`); `measure_temp` and `measure_clock` run only
if the matching sysfs file is missing. The kernel journal is read with at most one
`journalctl` call per run, and only the lines after the cursor saved in the state
file; the first run reads the retained kernel journal once, and those lines count.
Everything else is read from sysfs and `/proc`. A metric whose source is missing or
unparsable is omitted, never reported as 0. The file is replaced atomically (temp file
in the same directory, then `mv`).

### USB serial error counters

`textfile/.rpi-usb-errors.state` (hidden, so node-exporter ignores it) holds the two
counts, the newest timestamps and the journal cursor in one file, replaced atomically,
so a run either counts a line and advances the cursor or does neither. Counters are
totals since that file was created. Deleting it does not zero them: the next run
counts the lines still in the retained kernel journal again (Prometheus sees a counter
reset if the new total is lower).

- The USB metrics need the cron user to read the system journal: root, or membership
  in `adm` or `systemd-journal`. Without it journalctl prints a hint and may still exit
  0 with no entries; the script detects the hint and omits the USB metrics rather than
  report a healthy 0.
- If journalctl is missing or fails, the USB metrics are omitted and the state file is
  not touched; the next run that can read the journal counts the missed lines.
- A saved cursor that is older than the retained journal (vacuumed, or a volatile
  journal after a reboot) needs no action: journalctl (checked with systemd 252)
  continues from a retained entry. Lines lost with the old journal are never counted,
  so with a volatile journal errors from the last minute before a reboot can be missed.
- If journalctl rejects the saved cursor, the USB metrics are omitted on every run.
  Remove the `cursor=` line from the state file; the next run reads the retained kernel
  journal once, which can count some lines again.
- Timestamps come from the Pi clock. The Pi has no real-time clock, so a line logged
  before time synchronisation can carry a wrong time.
- The first run reads the whole retained journal. Install while the printer is idle.
- A corrupt state file is discarded with a warning on stderr, and the counters restart
  from the retained kernel journal.
- A run that finds another run holding the lock (`flock`, when installed) skips the USB
  metrics for that minute.
- An error shortly after a print job can be the printer's automatic power-off rather
  than a fault in the cable or the bus; compare the timestamp with the job times.

## Install / deploy

`setup_services.sh` calls `scripts/install-rpi-cron.sh`, which creates `textfile/` and installs a crontab line for the invoking user (`SUDO_USER` when run through sudo; root if run directly as root):

```
* * * * * <repo>/scripts/rpi-metrics.sh <repo>/textfile
```

The installer is `scripts/install-rpi-cron.sh <repo-dir>`. It refuses a repo
path containing characters other than `A-Za-z0-9_./+-` (cron treats `%` as a
newline and the shell would expand `$(...)`), keeps your other cron jobs, and
only rewrites the crontab if it could read it.

To deploy on an existing printer, only while it is idle:

```bash
git pull
./scripts/install-rpi-cron.sh "$PWD"
docker compose up -d node-exporter
```

Verify (HTTP only): `curl -s http://<host_ip>/nodeexporter/metrics | grep rpi_`

## Rollback

```bash
crontab -l | grep -vF 'scripts/rpi-metrics.sh' | crontab -   # as the user that installed it
git revert <commit>   # add -m 1 for a merge commit; or git checkout the previous docker-compose.yaml
docker compose up -d node-exporter   # recreates it without the flag and mount
rm -f textfile/rpi.prom textfile/.rpi-usb-errors.state textfile/.rpi-usb-errors.lock
```

## Tests

```bash
python3 -m unittest discover -s scripts -v
```

Uses PATH-stubbed `vcgencmd` and `journalctl` (the stub emulates `--cursor-file`).
The `flock` test runs only where `flock` is installed. If `promtool` is installed (or `RPI_PROMTOOL`
names a command such as `docker run --rm -i --entrypoint promtool prom/prometheus:v2.55.1`),
the output is also checked with `promtool check metrics`. CI runs it in
`.github/workflows/rpi-metrics-test.yml`.
