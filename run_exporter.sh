#!/usr/bin/env bash
# Simple wrapper to launch the lightweight metrics exporter as a background daemon
# It writes a pid file; logging goes to the exporter's own rotating exporter.log.

# Install dependencies (assuming Debian/Ubuntu)
sudo apt update
sudo apt install -y smartmontools iotop lm-sensors

# Resolve the directory of this script (handles symlinks)
SCRIPT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
PYTHON=${PYTHON:-python3}
PIDFILE="${SCRIPT_DIR}/exporter.pid"

# If a PID file exists and the process is still running, do not start another instance
if [ -f "$PIDFILE" ]; then
    if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
        echo "Exporter already running with PID $(cat "$PIDFILE")"
        exit 0
    else
        # Stale PID file – remove it
        rm -f "$PIDFILE"
    fi
fi

# Log via exporter.py's own rotating exporter.log; daemon stdout/stderr are
# discarded so duplicated log lines cannot grow exporter.log without bound.
nohup "$PYTHON" "${SCRIPT_DIR}/exporter.py" >/dev/null 2>&1 &
# Record its PID
echo $! > "$PIDFILE"

echo "Exporter started with PID $(cat "$PIDFILE")"
