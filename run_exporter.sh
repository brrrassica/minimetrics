#!/usr/bin/env bash
# Simple wrapper to launch the lightweight metrics exporter as a background daemon
# It writes a pid file; logging goes to the exporter's own rotating exporter.log.

# Install optional metrics tools only when they are missing and apt is
# available. Never touch the package manager on every start, and never assume
# a Debian/Ubuntu system.
# iotop needs root or CAP_NET_ADMIN and smartctl needs root or the disk
# group, but the daemon below is started as the plain invoking user. Without
# those privileges disk I/O and SMART metrics stay unmeasurable, so installing
# those two packages would be pointless — warn and skip them instead.
privileged=1
if [ "$(id -u)" -ne 0 ] && ! id -nG "$(id -un)" 2>/dev/null | grep -qw disk; then
    privileged=0
fi

missing=()
for entry in "smartmontools:smartctl" "iotop:iotop" "lm-sensors:sensors"; do
    package=${entry%%:*}
    tool=${entry##*:}
    [ "$privileged" -eq 0 ] && [ "$tool" != sensors ] && continue
    command -v "$tool" >/dev/null 2>&1 || missing+=("$package")
done
if [ "$privileged" -eq 0 ]; then
    echo "Warning: starting unprivileged (not root, not in the disk group):" \
        "the daemon cannot use iotop/smartctl, so disk I/O and SMART health" \
        "metrics will be N/A. Run as root or add the user to the disk group" \
        "to enable them." >&2
fi
if [ ${#missing[@]} -gt 0 ]; then
    if command -v apt-get >/dev/null 2>&1; then
        echo "Installing missing metrics tools: ${missing[*]}"
        sudo apt-get update
        sudo apt-get install -y "${missing[@]}"
    else
        echo "Missing optional metrics tools: ${missing[*]} (install them with your package manager)" >&2
    fi
fi

# Resolve the directory of this script (handles symlinks)
SCRIPT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
PID_HELPER="${SCRIPT_DIR}/pidfile.sh"
if [ ! -r "$PID_HELPER" ]; then
    echo "Missing PID helper at $PID_HELPER." >&2
    exit 1
fi
source "${SCRIPT_DIR}/pidfile.sh"
PYTHON=${PYTHON:-python3}
PIDFILE="${SCRIPT_DIR}/exporter.pid"

# Serialize concurrent starts. Without a lock, two invocations can both pass
# the liveness check below and launch duplicate exporters, with the second
# overwriting the first instance's PID file.
LOCKFILE="${SCRIPT_DIR}/.exporter.lock"
if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCKFILE"
    if ! flock -n 9; then
        echo "Another start is already in progress."
        exit 0
    fi
fi

# If a PID file exists and the process is still running, do not start another instance
if [ -f "$PIDFILE" ]; then
    if ! PID=$(read_exporter_pid "$PIDFILE" "${SCRIPT_DIR}/exporter.py"); then
        echo "PID file does not reference a running exporter; treating as stale."
        rm -f "$PIDFILE"
    elif kill -0 "$PID" 2>/dev/null; then
        echo "Exporter already running with PID $PID"
        exit 0
    else
        # Stale PID file – remove it
        rm -f "$PIDFILE"
    fi
fi

# Log via exporter.py's own rotating exporter.log; daemon stdout/stderr are
# discarded so duplicated log lines cannot grow exporter.log without bound.
# Close the lock descriptor in the child so the daemon does not hold it.
nohup "$PYTHON" "${SCRIPT_DIR}/exporter.py" >/dev/null 2>&1 9>&- &
# Record its PID
echo $! > "$PIDFILE"

echo "Exporter started with PID $(cat "$PIDFILE")"
