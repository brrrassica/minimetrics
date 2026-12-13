#!/usr/bin/env bash
# Shared PID-file handling for the exporter wrapper scripts.

# Print the PID stored in *file* when it is a single positive integer.
# Returns non-zero when the file is missing, unreadable, empty, or malformed.
read_valid_pid() {
    local pidfile=$1 pid
    [ -f "$pidfile" ] || return 1
    pid=$(cat "$pidfile" 2>/dev/null) || return 1
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    # Reject 0 (the current process group) and 1 (init), and values too large
    # for the shell's integer arithmetic, before they can reach kill.
    [ "$pid" -gt 1 ] 2>/dev/null || return 1
    printf '%s\n' "$pid"
}

# Print the PID from *file* only when it belongs to a process whose command
# line contains *expected_arg* as one whole argument (usually exporter.py).
# A recycled or unrelated PID is treated as stale rather than signaled.
read_exporter_pid() {
    local pidfile=$1 expected=$2 pid cmdline
    pid=$(read_valid_pid "$pidfile") || return 1
    [ -r "/proc/$pid/cmdline" ] || return 1
    cmdline=$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null) || return 1
    case $'\n'"$cmdline"$'\n' in
        *$'\n'"$expected"$'\n'*) ;;
        *) return 1 ;;
    esac
    printf '%s\n' "$pid"
}
