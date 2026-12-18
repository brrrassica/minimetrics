#!/usr/bin/env bash
# Simple wrapper to launch the lightweight metrics exporter as a background daemon
# It writes a pid file; logging goes to the exporter's own rotating exporter.log.

# Resolve the directory of this script (handles symlinks)
SCRIPT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
PID_HELPER="${SCRIPT_DIR}/pidfile.sh"
if [ ! -r "$PID_HELPER" ]; then
    echo "Missing PID helper at $PID_HELPER." >&2
    exit 1
fi
source "${SCRIPT_DIR}/pidfile.sh"

# Best-effort dependency install: only touch the system when a tool is
# actually missing and the host uses apt (Debian/Ubuntu). Startup must never
# depend on sudo prompting or the network, and non-apt systems are skipped.
if command -v apt-get >/dev/null 2>&1; then
    MISSING=""
    # Map each package to the command it provides.
    for pkg_tool in smartmontools:smartctl iotop:iotop lm-sensors:sensors; do
        pkg=${pkg_tool%%:*}
        tool=${pkg_tool##*:}
        command -v "$tool" >/dev/null 2>&1 || MISSING="$MISSING $pkg"
    done
    if [ -n "$MISSING" ]; then
        sudo apt-get update
        sudo apt-get install -y $MISSING
    fi
fi

PYTHON=${PYTHON:-python3}
PIDFILE="${SCRIPT_DIR}/exporter.pid"

# Serialize the start sequence: without this, two concurrent invocations can
# both pass the liveness check below and each spawn a daemon; the loser fails
# to bind the port and exits, but has already overwritten the winner's PID
# file, leaving the running exporter unmanageable. flock releases the lock
# automatically when this process exits, so no stale lock file can linger.
exec 9>"${SCRIPT_DIR}/.exporter.lock"
if ! flock -n 9; then
    echo "Another start invocation is in progress; not starting a second exporter."
    exit 0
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
nohup "$PYTHON" "${SCRIPT_DIR}/exporter.py" >/dev/null 2>&1 &
# Record its PID (while still holding the start lock)
echo $! > "$PIDFILE"

echo "Exporter started with PID $(cat "$PIDFILE")"
