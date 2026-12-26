#!/usr/bin/env python3
import json
import math
import os
import re
import subprocess
import threading
import time
import signal
import sys
import logging
from logging.handlers import RotatingFileHandler
import atexit
import http.server
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Directory containing this script; used to anchor the log file (and CONFIG_PATH
# below) next to the exporter rather than in the caller's working directory.
# When bundled as a zipapp, __file__ points inside the archive (whose parent
# entry is the .pyz file itself), so anchor to the directory holding the .pyz.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT_DIR = _SCRIPT_DIR if os.path.isdir(_SCRIPT_DIR) else os.path.dirname(_SCRIPT_DIR)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        # Cap on-disk growth: 5 MB per file, 3 backups (~20 MB total).
        RotatingFileHandler(
            os.path.join(SCRIPT_DIR, 'exporter.log'),
            maxBytes=5 * 1024 * 1024,
            backupCount=3
        ),
        logging.StreamHandler(sys.stdout)
    ]
)
logger.info("Logging initialized")

# Global reference to the HTTP server for graceful shutdown
_http_server = None
_shutdown_event = threading.Event()
# Signal number that triggered shutdown (0 if no signal was received); used by
# main() to report a conventional 128+signum exit status.
_shutdown_signum = 0

# Path to the JSON configuration file located next to this script
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")

# Default configuration values
DEFAULT_CONFIG = {
    "mode": "metal",  # "metal" or "vm"
    "interval": 15,    # collection interval in seconds
    "port": 9100       # HTTP port for Prometheus metrics
}

# Global dictionary that holds the latest metric values
metrics = {}
metrics_lock = threading.Lock()
# Unix timestamp of the last fully successful collect(); 0 until the first
# success. Scrapes are served as stale (503) when this falls too far behind.
last_success_ts = 0.0
# Interval (seconds) the collector thread is currently using; used together
# with MAX_STALE_INTERVALS to decide whether served data is stale.
collection_interval = DEFAULT_CONFIG["interval"]
# Number of collection intervals after which data is considered stale.
MAX_STALE_INTERVALS = 3


def get_metrics_snapshot() -> dict:
    """Return a copy of the current metrics safe to iterate during scrapes."""
    with metrics_lock:
        return dict(metrics)

def get_snapshot_and_freshness() -> tuple:
    """Return ``(metrics copy, last_success_ts, collection_interval)`` atomically.

    collect() publishes the metrics, the success timestamp and the interval
    under one lock, so a scrape must read all three under one lock too.
    Reading them separately could pair an older snapshot with a newer
    timestamp, stamping one-interval-old values as just-collected and
    defeating the staleness gate.
    """
    with metrics_lock:
        return dict(metrics), last_success_ts, collection_interval

def load_config() -> dict:
    """Load configuration from *config.json*.

    The function merges the user‑provided values with :data:`DEFAULT_CONFIG`.
    It normalises the ``mode`` field to lower‑case and validates that it is either
    ``"metal"`` or ``"vm"`` – otherwise the default ``"metal"`` is used.
    """
    # Called every collection cycle, so keep these at debug level to avoid
    # flooding exporter.log.
    logger.debug("Loading config from %s", CONFIG_PATH)
    try:
        cfg = {}
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        logger.debug(f"Loaded config: {cfg}")
    except Exception as e:
        logger.warning(f"Config load failed ({e}), using defaults")
        # Missing file or malformed JSON – fall back to defaults
        cfg = {}
    if not isinstance(cfg, dict):
        logger.warning(f"Config root is not an object ({type(cfg).__name__}), using defaults")
        cfg = {}
    # Merge defaults
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    if isinstance(cfg["mode"], str):
        cfg["mode"] = cfg["mode"].lower()
    else:
        logger.warning(f"Config mode is not a string ({cfg['mode']!r}), using default")
        cfg["mode"] = "metal"
    if cfg["mode"] not in ("metal", "vm"):
        cfg["mode"] = "metal"
    # Validate interval: must be a finite number > 0, otherwise time.sleep()
    # would spin hot (0), reject inf/NaN, or raise TypeError/ValueError every
    # cycle. A non-finite value would also permanently defeat the staleness gate.
    interval = cfg["interval"]
    if isinstance(interval, str):
        try:
            interval = float(interval)
        except ValueError:
            interval = None
    if (isinstance(interval, bool) or not isinstance(interval, (int, float))
            or not math.isfinite(interval) or interval <= 0):
        logger.warning(f"Config interval must be a number > 0 ({cfg['interval']!r}), using default")
        interval = DEFAULT_CONFIG["interval"]
    cfg["interval"] = interval
    # Validate port: must be an integer in 1-65535, otherwise the HTTP server
    # would fail with a cryptic bind OSError after the collector already runs.
    port = cfg["port"]
    if isinstance(port, str):
        try:
            port = int(port)
        except ValueError:
            port = None
    elif isinstance(port, float) and port.is_integer():
        port = int(port)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        logger.warning(f"Config port must be an integer in 1-65535 ({cfg['port']!r}), using default")
        port = DEFAULT_CONFIG["port"]
    cfg["port"] = port
    logger.debug(f"Final config mode: {cfg['mode']}, interval: {cfg['interval']}, port: {cfg['port']}")
    return cfg

def run_cmd(command: str) -> str:
    """Execute *command* and return its stdout as a string.

    Errors are silenced – an empty string is returned on failure.
    """
    logger.debug("Running command: %s", command)
    try:
        output = subprocess.check_output(command, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=30)
        logger.debug(f"Command '{command}' succeeded, output length: {len(output)}")
        return output
    except subprocess.TimeoutExpired:
        logger.error(f"Command '{command}' timed out after 30s")
        return ""
    except Exception as e:
        logger.warning(f"Command '{command}' failed: {e}")
        return ""

def run_cmd_checked(command: str) -> tuple:
    """Execute *command* and return ``(returncode, stdout)``.

    Unlike :func:`run_cmd`, stdout is preserved when the command exits
    non-zero (smartctl reports failing health with a non-zero exit status),
    and ``None`` is returned as the returncode when the command could not
    be run at all (missing, timed out, or failed to start).
    """
    logger.debug("Running command: %s", command)
    try:
        proc = subprocess.run(
            command, shell=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30
        )
        logger.debug(f"Command '{command}' exited {proc.returncode}, output length: {len(proc.stdout)}")
        return proc.returncode, proc.stdout
    except subprocess.TimeoutExpired:
        logger.error(f"Command '{command}' timed out after 30s")
        return None, ""
    except Exception as e:
        logger.warning(f"Command '{command}' failed: {e}")
        return None, ""

# ---------------------------------------------------------------------------
# Metric collection helpers (each returns a numeric value or a tuple of values)
# ---------------------------------------------------------------------------

def cpu_usage() -> float:
    """Parse ``top -bn2`` to obtain the overall CPU usage percentage.

    Batch mode needs two iterations: the ``%Cpu(s)`` summary of the first
    frame is an average since boot, so only the last frame reflects the
    current utilization. The line ``%Cpu(s):  2.0 us,  1.0 sy, … 96.5 id, …``
    is used – the idle percentage is subtracted from 100 %.
    """
    try:
        out = run_cmd("top -bn2")
        cpu_lines = [line for line in out.splitlines() if "%Cpu" in line]
        if not cpu_lines:
            logger.warning("No CPU line found in top output")
            return float("nan")
        # procps-ng may emit ``id,`` instead of ``id``.
        match = re.search(r"(\d+(?:\.\d+)?)\s+id\b", cpu_lines[-1])
        if not match:
            logger.debug("No idle value found on CPU line: %s", cpu_lines[-1])
            return float("nan")
        idle = float(match.group(1))
        logger.debug(f"CPU idle: {idle}%, usage: {100.0 - idle}%")
        return 100.0 - idle
    except Exception as e:
        logger.error(f"CPU usage collection failed: {e}")
        return float("nan")


def memory_usage() -> float:
    """Parse ``free -b`` and return memory usage as a percentage of total.
    """
    try:
        out = run_cmd("free -b")
        for line in out.splitlines():
            if line.startswith("Mem:"):
                parts = line.split()
                try:
                    total = int(parts[1])
                    used = int(parts[2])
                    # Zero total (e.g. "Mem: 0 0 0") means unmeasurable, not
                    # empty-but-healthy: export NaN like the other collectors.
                    percent = (used / total) * 100.0 if total else float("nan")
                    logger.debug(f"Memory: used {used}/{total} ({percent}%)")
                    return percent
                except Exception as e:
                    logger.debug(f"Memory parse error: {e}")
                    continue
        logger.warning("No Mem line found in free output")
        return float("nan")
    except Exception as e:
        logger.error(f"Memory usage collection failed: {e}")
        return float("nan")


IOTOP_UNIT_MULTIPLIERS = {
    "B": 1,
    "K": 1024,
    "M": 1024 ** 2,
    "G": 1024 ** 3,
    "T": 1024 ** 4,
}


def parse_iotop_rate(line: str, label: str) -> float | None:
    """Return the rate after *label* in bytes/second, or ``None`` if absent.

    ``iotop`` may use ``B/s``, ``K/s``, ``M/s``, ``G/s`` (or ``KiB/s`` etc.),
    so the unit is normalized before the caller converts to MB/s.
    """
    pattern = rf"{re.escape(label)}\s*(\d+(?:\.\d+)?)\s*([BKMGT]i?B?)/s"
    match = re.search(pattern, line, re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1))
    multiplier = IOTOP_UNIT_MULTIPLIERS[match.group(2)[0].upper()]
    return value * multiplier


def disk_io() -> tuple:
    """Run ``iotop -b -n1 -qqq`` and extract total read/write megabytes per second.

    The output contains lines like ``Total DISK READ: 0.00 B/s  Total DISK WRITE: 0.00 B/s``.
    """
    try:
        out = run_cmd("iotop -b -n1 -qqq")
        read = None
        write = None
        for line in out.splitlines():
            if "Total DISK READ:" in line:
                rate = parse_iotop_rate(line, "Total DISK READ:")
                if rate is None:
                    logger.warning("Could not parse disk read rate: %s", line)
                else:
                    read = rate
            if "Total DISK WRITE:" in line:
                rate = parse_iotop_rate(line, "Total DISK WRITE:")
                if rate is None:
                    logger.warning("Could not parse disk write rate: %s", line)
                else:
                    write = rate
        # Convert bytes per second to megabytes per second. NaN marks a rate
        # that could not be collected (iotop missing/timed out, or output
        # without a parseable Total line) instead of a fake 0 that would be
        # indistinguishable from an idle disk.
        read_mb = read / (1024 * 1024) if read is not None else float("nan")
        write_mb = write / (1024 * 1024) if write is not None else float("nan")
        logger.debug(f"Disk I/O: read {read_mb} MB/s, write {write_mb} MB/s")
        return read_mb, write_mb
    except Exception as e:
        logger.error(f"Disk I/O collection failed: {e}")
        return float("nan"), float("nan")


def network_io() -> tuple:
    """Read ``/proc/net/dev`` and sum received and transmitted megabytes across all interfaces.
    """
    try:
        out = run_cmd("cat /proc/net/dev")
        recv = 0
        trans = 0
        interfaces = 0
        for line in out.splitlines():
            if ':' in line:
                _, data = line.split(':', 1)
                fields = data.split()
                if len(fields) >= 16:
                    try:
                        recv += int(fields[0])
                        trans += int(fields[8])
                        interfaces += 1
                    except Exception as e:
                        logger.debug(f"Network parse error for line: {e}")
                        pass
        # Convert bytes to megabytes
        if interfaces == 0:
            # Nothing parsed (e.g. /proc/net/dev missing or unreadable), so
            # there is no real value to export; 0.0 would fake zero traffic.
            logger.warning("No usable interfaces found in /proc/net/dev")
            return float("nan"), float("nan")
        recv_mb = recv / (1024 * 1024)
        trans_mb = trans / (1024 * 1024)
        logger.debug(f"Network I/O: {interfaces} interfaces, recv {recv_mb} MB, trans {trans_mb} MB")
        return recv_mb, trans_mb
    except Exception as e:
        logger.error(f"Network I/O collection failed: {e}")
        return float("nan"), float("nan")


def process_count() -> int:
    """Count the number of processes using ``ps -e --no-headers | wc -l``.

    Returns -1 when the count cannot be obtained, since a live system can
    never have zero processes and 0 would be indistinguishable from real data.
    """
    try:
        out = run_cmd("ps -e --no-headers | wc -l").strip()
        if not out.isdigit():
            logger.error(f"Process count failed: unexpected output {out!r}")
            return -1
        count = int(out)
        if count <= 0:
            logger.error(f"Process count failed: invalid count {count}")
            return -1
        logger.debug(f"Process count: {count}")
        return count
    except Exception as e:
        logger.error(f"Process count failed: {e}")
        return -1


# Filesystem types that are pseudo filesystems (or read-only image mounts)
# rather than real block-device storage; matched against df's Type column.
PSEUDO_FILESYSTEM_TYPES = frozenset(
    ("tmpfs", "devtmpfs", "ramfs", "squashfs", "overlay", "iso9660")
)


def _is_block_filesystem(device: str, fstype: str) -> bool:
    """Return True for real block-device filesystems worth tracking.

    Filtering uses the filesystem *type* (df's Type column), not substrings of
    the device name: e.g. ``/dev/loop0`` usually carries a squashfs snap mount
    whose name contains none of the type substrings and would otherwise be
    exported as 100% used, skewing the aggregate. Loop and ram devices are
    also excluded explicitly.
    """
    return (
        device.startswith('/dev/')
        and fstype not in PSEUDO_FILESYSTEM_TYPES
        and not device.startswith('/dev/loop')
        and not device.startswith('/dev/ram')
    )


def _block_filesystem_stats() -> list:
    """Run ``df -B1 -T`` and return (device, fstype, total, used) tuples.

    GNU df wraps device names longer than the Filesystem column onto their own
    line (common for ``/dev/mapper/...`` LVM paths): the name appears alone on
    one line and the remaining fields on the next. Such continuation lines are
    joined before parsing so those filesystems aren't silently dropped.
    """
    stats = []
    pending_device = None
    for line in run_cmd("df -B1 -T").splitlines():
        if line.startswith("Filesystem"):
            pending_device = None
            continue
        parts = line.split()
        if not parts:
            continue
        if len(parts) == 1:
            # Device name wrapped onto its own line; stats follow on the next.
            pending_device = parts[0]
            continue
        if pending_device is not None:
            if len(parts) >= 6:
                parts = [pending_device] + parts
            pending_device = None
        # The "Mounted on" column may contain spaces, so only require the six
        # fixed columns and treat everything after them as the mount point.
        if len(parts) < 7:
            continue
        device, fstype = parts[0], parts[1]
        try:
            total = int(parts[2])
            used = int(parts[3])
        except Exception as e:
            logger.debug(f"Filesystem parse error for {device}: {e}")
            continue
        if _is_block_filesystem(device, fstype):
            stats.append((device, fstype, total, used))
    return stats


def filesystem_usage(stats: list | None = None) -> float:
    """Aggregate filesystem usage from ``df -B1 -T`` (bytes) and return the overall % used.

    *stats* may be a snapshot from :func:`_block_filesystem_stats` so the
    aggregate and per-device metrics come from the same ``df`` output.
    """
    try:
        total = 0
        used = 0
        if stats is None:
            stats = _block_filesystem_stats()
        for _device, _fstype, fs_total, fs_used in stats:
            total += fs_total
            used += fs_used
        percent = (used / total) * 100.0 if total else float("nan")
        logger.debug(f"Aggregate filesystem: {percent}% used ({used}/{total} bytes)")
        return percent
    except Exception as e:
        logger.error(f"Filesystem usage collection failed: {e}")
        return float("nan")


def per_device_filesystem_usage(stats: list | None = None) -> dict:
    """Parse ``df -B1 -T`` and return a dict mapping device names to usage percent for block devices.

    *stats* may be a snapshot from :func:`_block_filesystem_stats` shared with
    :func:`filesystem_usage` so both metrics describe the same filesystems.
    """
    try:
        usage = {}
        if stats is None:
            stats = _block_filesystem_stats()
        for device, _fstype, total, used in stats:
            # Zero-total device: usage is unmeasurable, so export NaN (like
            # the aggregate collector) instead of a fake healthy 0.0.
            usage[device] = (used / total) * 100.0 if total else float("nan")
        logger.debug(f"Per-device filesystem: {len(usage)} block devices tracked")
        return usage
    except Exception as e:
        logger.error(f"Per-device filesystem collection failed: {e}")
        return {}


def temperature() -> float:
    """Parse ``sensors`` output and return the average temperature in Celsius.
    """
    try:
        out = run_cmd("sensors")
        temps = []
        for line in out.splitlines():
            # Match a "<label>: +45.0°C" reading, e.g. coretemp's
            # "Package id 0:"/"Core 0:", k10temp's "Tdie:", or "temp1:".
            # Anchoring on the label colon instead of the literal "temp"
            # substring keeps the common CPU sources parseable and naturally
            # ignores annotations like "(high = +84.0°C)" that never follow
            # the colon directly.
            match = re.match(r"^[^:]+:\s*\+?(\d+(?:\.\d+)?)\s*°C", line)
            if match:
                try:
                    temps.append(float(match.group(1)))
                except Exception as e:
                    logger.debug(f"Temperature parse error: {e}")
                    pass
        if not temps:
            logger.warning("No temperature readings found in sensors output")
            return float("nan")
        avg = sum(temps) / len(temps)
        logger.debug(f"Temperature: {len(temps)} sensors, avg {avg}°C")
        return avg
    except Exception as e:
        logger.error(f"Temperature collection failed: {e}")
        return float("nan")


def smart_health() -> int:
    """Query all block devices with lsblk, check SMART health for each supported disk.
    Returns 0 if any disk FAILED, -1 if any disk's health could not be assessed
    (smartctl missing, timed out, or produced an unrecognized/empty result), and
    1 only if all supported disks PASSED. Ignores disks where smartctl explicitly
    reports SMART unavailable. Unknown results never mask a later FAILED disk.
    """
    try:
        # Get list of disk names
        lsblk_out = run_cmd("lsblk -nd --output NAME")
        disks = [disk.strip() for disk in lsblk_out.splitlines() if disk.strip()]
        # Virtual loop devices cannot be queried by smartctl and would look
        # like failed checks, so they are excluded up front.
        disks = [disk for disk in disks if not disk.startswith("loop")]
        if not disks:
            logger.warning("No disks found (lsblk produced no usable output)")
            return -1

        verified = 0
        unavailable = 0
        # Aggregate result: 1 (all PASSED) unless some disk could not be
        # assessed. A FAILED disk anywhere must win over earlier unknowns,
        # so the scan continues past unknowns instead of returning early.
        result = 1
        for disk in disks:
            device = f"/dev/{disk}"
            rc, out = run_cmd_checked(f"smartctl -a {device}")
            lines = out.splitlines()

            if not out.strip():
                # smartctl is missing, timed out, or failed before printing
                # anything: the health check could not run. Keep scanning so a
                # later disk cannot be masked by this unknown result.
                logger.warning(f"smartctl produced no output for {device} (rc={rc}), health unknown")
                result = -1
                continue

            # Check health first: NVMe (and some other) devices report the
            # overall-health line without the ATA-specific "SMART support is:"
            # section, so capability detection must not gate it.
            health_lines = [line for line in lines if "SMART overall-health self-assessment test result" in line]

            if health_lines:
                health = health_lines[0]
                if "FAILED" in health:
                    logger.warning(f"SMART health: FAILED on {device}")
                    return 0
                if "PASSED" not in health:
                    # An unrecognized result (e.g. UNKNOWN) is not a pass.
                    logger.warning(f"SMART health: unknown result on {device}: {health}")
                    result = -1
                    continue
                verified += 1
                logger.debug(f"SMART health: PASSED on {device}")
                continue

            # No health line: distinguish "SMART not supported" (ignore the
            # disk) from "SMART available but health unknown" (report N/A).
            supported = any("SMART support is:" in line and "Available" in line for line in lines)
            smart_unavailable = any("SMART support is:" in line and "Unavailable" in line for line in lines)

            if smart_unavailable and not supported:
                logger.debug(f"SMART not supported on {device}, ignoring")
                unavailable += 1
                continue
            if supported:
                logger.warning(f"No health result found for {device} (rc={rc}), health unknown")
            else:
                logger.warning(f"smartctl could not query {device} (rc={rc}), health unknown")
            result = -1
            continue

        if verified == 0:
            # Nothing was actually assessed (e.g. every disk reports SMART
            # unavailable): report N/A rather than a false PASSED.
            logger.warning(f"No disk health could be verified ({unavailable} unavailable), reporting N/A")
            return -1

        logger.debug(f"All SMART health checks passed ({verified} verified, {unavailable} unavailable)")
        return result
        
    except Exception as e:
        logger.error(f"SMART health collection failed: {e}")
        return -1


def swap_usage_percent() -> float:
    """Parse ``free -b`` and return swap usage as a percentage of total."""
    try:
        out = run_cmd("free -b")
        for line in out.splitlines():
            if line.startswith("Swap:"):
                parts = line.split()
                try:
                    total = int(parts[1])
                    used = int(parts[2])
                    # Zero total (no swap configured) means unmeasurable, not
                    # empty-but-healthy: export NaN per the README contract.
                    percent = (used / total) * 100.0 if total else float("nan")
                    logger.debug(f"Swap: used {used}/{total} ({percent}%)")
                    return percent
                except Exception as e:
                    logger.debug(f"Swap parse error: {e}")
                    continue
        logger.warning("No Swap line found in free output")
        return float("nan")
    except Exception as e:
        logger.error(f"Swap usage collection failed: {e}")
        return float("nan")


def network_dropped_packets():
    """Read ``/proc/net/dev`` and sum dropped packets across all interfaces."""
    try:
        out = run_cmd("cat /proc/net/dev")
        dropped = 0
        interfaces = 0
        for line in out.splitlines():
            if ':' in line:
                _, data = line.split(':', 1)
                fields = data.split()
                if len(fields) >= 4:
                    try:
                        dropped += int(fields[3])
                        if len(fields) >= 12:
                            dropped += int(fields[11])
                        interfaces += 1
                    except Exception as e:
                        logger.debug(f"Dropped packets parse error: {e}")
                        pass
        if interfaces == 0:
            # Nothing parsed (e.g. /proc/net/dev missing or unreadable), so
            # there is no real value to export; 0 would fake zero drops.
            logger.warning("No usable interfaces found in /proc/net/dev")
            return float("nan")
        logger.debug(f"Network dropped packets: {dropped} across {interfaces} interfaces")
        return dropped
    except Exception as e:
        logger.error(f"Network dropped packets collection failed: {e}")
        return float("nan")
# ---------------------------------------------------------------------------
# Collector loop – runs every *interval* seconds and populates the global *metrics*
# ---------------------------------------------------------------------------

def sanitize_device_name(device: str) -> str:
    """Reversibly encode *device* for use in a per-device metric name.

    The ``/dev/`` prefix is dropped and every remaining non-alphanumeric
    character (including ``/`` and ``_``) is escaped as ``_`` followed by the
    two-digit hex code of its UTF-8 byte. The mapping is injective, so
    distinct devices such as ``/dev/foo-bar`` and ``/dev/foo_bar`` — which
    both collapsed to ``dev_foo_bar`` before — always yield distinct metric
    keys, and the original device name can be recovered from the metric name.
    """
    name = device[len('/dev/'):] if device.startswith('/dev/') else device.lstrip('/')
    encoded = []
    for char in name:
        if ('a' <= char <= 'z') or ('A' <= char <= 'Z') or ('0' <= char <= '9'):
            encoded.append(char)
        else:
            encoded.extend(f"_{byte:02X}" for byte in char.encode("utf-8"))
    return ''.join(encoded)


def collect():
    logger.debug("Starting collect()")
    global metrics, last_success_ts, collection_interval
    try:
        cfg = load_config()
        mode = cfg["mode"]
        # collect() re-reads config.json every cycle (so mode hot-reloads);
        # pick up interval edits each cycle too instead of sleeping on the
        # value cached at thread startup.
        interval = cfg["interval"]
        logger.debug(f"Collecting metrics in mode: {mode}")
        # Build a complete set off to the side so scrapers never observe
        # partially collected values.
        new_metrics = {
            "cpu_usage_percent": cpu_usage(),
            "memory_usage_percent": memory_usage(),
        }
        rd, wr = disk_io()
        # disk_io() returns instantaneous MB/s rates, so these are gauges
        # (not _total counters, which Prometheus treats as monotonic).
        new_metrics["disk_read_megabytes_per_second"] = rd
        new_metrics["disk_write_megabytes_per_second"] = wr
        rx, tx = network_io()
        new_metrics["network_receive_megabytes_total"] = rx
        new_metrics["network_transmit_megabytes_total"] = tx
        processes = process_count()
        if processes >= 0:
            new_metrics["process_count"] = processes
        # Take one df snapshot so the aggregate and per-device filesystem
        # metrics describe the same filesystems within a scrape.
        fs_stats = _block_filesystem_stats()
        new_metrics["filesystem_usage_percent"] = filesystem_usage(fs_stats)
        # Per-device filesystem usage metrics
        device_usage = per_device_filesystem_usage(fs_stats)
        for device, percent in device_usage.items():
            # Sanitize device name for metric key - Prometheus compatible.
            # The encoding is reversible/injective so distinct devices never
            # collide into the same key (see sanitize_device_name()).
            metric_name = f"filesystem_usage_percent_{sanitize_device_name(device)}"
            new_metrics[metric_name] = percent
        # Swap usage percent
        new_metrics["swap_usage_percent"] = swap_usage_percent()
        # Network dropped packets total
        new_metrics["network_dropped_packets_total"] = network_dropped_packets()
        if mode == "metal":
            new_metrics["temperature_celsius"] = temperature()
            new_metrics["smart_health_status"] = smart_health()
        else:
            # VM mode skips hardware-specific metrics, so no sensor reading
            # exists. Omit the key (like process_count) instead of exporting
            # a fabricated 0.0°C that dashboards would show as real data.
            # smart_health_status keeps its documented -1 (N/A) sentinel.
            new_metrics["smart_health_status"] = -1
        # Publish under the same lock used by scrapers. Rebuilding the dict
        # also removes per-device keys for devices that disappeared.
        with metrics_lock:
            metrics.clear()
            metrics.update(new_metrics)
            last_success_ts = time.time()
            # Publish the interval actually used so the staleness gate
            # denominates MAX_STALE_INTERVALS against the live config value.
            collection_interval = interval
        logger.info(f"Metrics collected successfully: {len(new_metrics)} keys")
        return interval
    except Exception as e:
        # Keep last good metrics; a collection failure must not wipe them or
        # advance the freshness timestamp.
        logger.error(f"Error in collect(): {e}", exc_info=True)
        # Ensure metrics dict is not corrupted
        with metrics_lock:
            if not isinstance(metrics, dict):
                metrics = {}
                logger.error("Metrics dict corrupted, reset to empty")
        return None


def collector_thread():
    global collection_interval
    logger.info("Collector thread starting")
    cfg = load_config()
    interval = cfg["interval"]
    collection_interval = interval
    logger.info(f"Collector thread running with interval {interval}s")
    while not _shutdown_event.is_set():
        try:
            # collect() returns the interval it loaded from config (or None
            # on failure), so an interval edit takes effect on the next
            # cycle instead of only after a restart.
            interval = collect() or interval
            time.sleep(interval)
        except Exception as e:
            logger.error(f"Collector thread error: {e}", exc_info=True)
            time.sleep(5)  # Backoff on error
    logger.info("Collector thread shutting down")

# ---------------------------------------------------------------------------
# HTTP exporter – Prometheus text exposition format
# ---------------------------------------------------------------------------

class MetricsHandler(http.server.BaseHTTPRequestHandler):
    # Drop stalled clients instead of letting one hung connection block
    # request handling indefinitely.
    timeout = 30

    def do_GET(self):
        logger.debug(f"Handling GET request for path: {self.path}")
        # Once a status line has been written the response is committed: a
        # second send_response() would corrupt it or raise on a dead socket.
        response_started = False
        try:
            # BaseHTTPRequestHandler.path includes the query string
            # (e.g. "/metrics?x=1"); compare only the path component so
            # param-carrying scrape URLs still reach the snapshot logic.
            if urlparse(self.path).path != "/metrics":
                self.send_response(404)
                response_started = True
                self.end_headers()
                logger.warning(f"404 for path: {self.path}")
                return
            snapshot, last_success, interval = get_snapshot_and_freshness()
            # Serve 503 instead of frozen last-good values when the collector
            # has never succeeded or has been failing for several intervals.
            now = time.time()
            if last_success == 0.0 or now - last_success > interval * MAX_STALE_INTERVALS:
                logger.error(
                    f"Serving 503 for /metrics: no fresh data "
                    f"(last success ts={last_success}, now={now}, interval={interval})"
                )
                self.send_response(503)
                response_started = True
                self.end_headers()
                return
            snapshot["exporter_last_collection_timestamp"] = last_success
            lines = []
            for name, value in snapshot.items():
                metric_type = "counter" if name.endswith("_total") else "gauge"
                lines.append(f"# HELP {name} {name.replace('_', ' ')}")
                lines.append(f"# TYPE {name} {metric_type}")
                if isinstance(value, float):
                    value_str = "%.3f" % value
                else:
                    value_str = str(value)
                lines.append(f"{name} {value_str}")
            output = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            response_started = True
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.end_headers()
            self.wfile.write(output)
            logger.debug(f"Served /metrics: {len(snapshot)} metrics, {len(output)} bytes")
        except Exception as e:
            logger.error(f"Error serving /metrics: {e}", exc_info=True)
            if response_started:
                # Headers are already on the wire (e.g. client disconnected
                # mid-write); nothing can be salvaged by writing more.
                return
            try:
                self.send_error(500)
            except Exception:
                logger.debug("Could not send 500 response", exc_info=True)

    # Suppress default logging to stdout/stderr
    def log_message(self, *args, **kwargs):
        pass


def shutdown_handler(signum, frame):
    """Handle shutdown signals (SIGINT, SIGTERM) gracefully."""
    logger.info(f"Received signal {signum}, initiating graceful shutdown...")
    _shutdown_event.set()
    # Do not sys.exit() here: SystemExit raised at an arbitrary bytecode
    # boundary can unwind through unrelated try/except/finally cleanup, and
    # it would exit with status 0, making a signal-initiated stop
    # indistinguishable from successful completion. Raising KeyboardInterrupt
    # instead unwinds serve_forever into main()'s existing KeyboardInterrupt
    # branch, which turns this into a conventional 128+signum exit status.
    global _shutdown_signum
    _shutdown_signum = signum
    raise KeyboardInterrupt

def start_http_server():
    global _http_server
    cfg = load_config()
    port = cfg["port"]
    logger.info(f"Starting HTTP server on port {port}")
    
    # Set up signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)
    
    # Register atexit handler for cleanup
    atexit.register(cleanup)
    
    try:
        # Create server without binding first, then set allow_reuse_address before binding
        # ThreadingHTTPServer handles each connection in its own thread, so a
        # single hung client cannot block other scrapes (and MetricsHandler's
        # `timeout` drops stalled readers).
        httpd = http.server.ThreadingHTTPServer(("", port), MetricsHandler, bind_and_activate=False)
        httpd.allow_reuse_address = True
        httpd.server_bind()
        httpd.server_activate()
        _http_server = httpd
        logger.info("HTTP server started successfully")
        httpd.serve_forever()
    except OSError as e:
        logger.error(f"Port binding failed (perhaps in use?): {e}")
        raise
    except Exception as e:
        logger.error(f"HTTP server failed: {e}", exc_info=True)
        raise

def cleanup():
    """Clean up resources on shutdown."""
    global _http_server
    if _http_server:
        logger.info("Shutting down HTTP server...")
        _http_server.shutdown()
        _http_server.server_close()
        _http_server = None
        logger.info("HTTP server shut down successfully")

# ---------------------------------------------------------------------------
# Main entry point – start collector thread and HTTP server
# ---------------------------------------------------------------------------

def main():
    logger.info("Starting exporter...")
    try:
        threading.Thread(target=collector_thread, daemon=True).start()
        logger.info("Collector thread started")
        start_http_server()
    except KeyboardInterrupt:
        signum = _shutdown_signum or signal.SIGINT
        logger.info(f"Main loop interrupted by signal {signum}")
        # Conventional 128+signum exit status so supervisors can distinguish
        # a signal-initiated stop from successful completion (exit 0).
        sys.exit(128 + signum)
    except Exception as e:
        logger.error(f"Main startup failed: {e}")
        raise
    finally:
        cleanup()

if __name__ == "__main__":
    main()
