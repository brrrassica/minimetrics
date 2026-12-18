# Lightweight Prometheus Node Exporter

A minimal, self‑contained metrics exporter written in **Python 3** with a tiny **Bash** wrapper. It collects a curated set of system metrics suitable for both bare‑metal servers and VMs while keeping the memory footprint low.

## Features
- Low‑cardinality Prometheus exposition format (text protocol)
- Configurable mode (`metal` or `vm`) via a JSON file (`config.json`)
- Background collector (default 15 s interval) and HTTP endpoint on `/metrics`
- No external Python dependencies – only the Python standard library
- Simple Bash wrapper (`run_exporter.sh`) that daemonises the process and handles logging

## Metrics Exported
| Metric | Description |
|--------|-------------|
| `cpu_usage_percent` | Overall CPU usage percentage |
| `memory_usage_percent` | Memory usage percentage |
| `swap_usage_percent` | Swap usage percentage |
| `disk_read_megabytes_per_second` | Disk read rate (megabytes per second) |
| `disk_write_megabytes_per_second` | Disk write rate (megabytes per second) |
| `network_receive_megabytes_total` | Total network received megabytes (cumulative) |
| `network_transmit_megabytes_total` | Total network transmitted megabytes (cumulative) |
| `network_dropped_packets_total` | Total dropped packets across all interfaces |
| `process_count` | Number of processes (omitted when collection fails) |
| `filesystem_usage_percent` | Aggregate filesystem usage percentage |
| `filesystem_usage_percent_{device}` | Filesystem usage percentage per block device, with the `/dev/` prefix dropped and other non-alphanumeric characters hex-escaped (e.g., `filesystem_usage_percent_sda1`) |
| `exporter_last_collection_timestamp` | Unix timestamp of the last fully successful collection |
| `temperature_celsius` | Average temperature (metal only) |
| `smart_health_status` | SMART health (1 = PASSED, 0 = FAILED, -1 = N/A) |

Metrics ending in `_total` are exposed as **counters** (cumulative); all other metrics are exposed as **gauges**. Network metrics use megabytes for better readability; disk I/O rates are gauges (megabytes per second), not counters. Per-device filesystem metrics are dynamically generated for block devices only (e.g., /dev/sda1), increasing cardinality slightly.

Failed collections are never exported as a fake `0`: when the underlying command is missing, times out, or prints unparseable output, the affected metric is exported as **`NaN`** (rendered as `nan` in the exposition, e.g. `cpu_usage_percent nan`) or omitted entirely — `process_count` and per-device filesystem metrics are omitted, and `smart_health_status` reports `-1` (N/A). Alerting rules can treat `NaN` as "not currently measurable".

If the collector never completed a cycle, or has been failing for more than 3 collection intervals, `/metrics` responds with **503 Service Unavailable** instead of serving stale values.

## Installation
```bash
# Clone the repository (or copy the files into a directory)
git clone https://github.com/yourorg/minimetrics.git
cd minimetrics

# Ensure the script is executable
chmod +x run_exporter.sh exporter.py
```

## Configuration (`config.json`)
```json
{
  "mode": "metal",   // "metal" or "vm"
  "interval": 15,     // collection interval in seconds
  "port": 9100        // HTTP port for Prometheus to scrape
}
```

- **Metal** mode enables temperature and SMART health collection.
- **VM** mode skips hardware‑specific metrics.

## Running the Exporter
```bash
# Start the exporter as a background daemon
./run_exporter.sh

# The process writes its PID to exporter.pid and logs to exporter.log
```

The collector runs as the invoking user. `iotop` requires root (or `CAP_NET_ADMIN`) and `smartctl` requires root or membership in the `disk` group; when started unprivileged, `run_exporter.sh` skips installing them and warns that `disk_read/write_megabytes_per_second` and `smart_health_status` will be N/A.

Prometheus can be configured to scrape the exporter:
```yaml
scrape_configs:
  - job_name: 'mini_metrics'
    static_configs:
      - targets: ['<host_ip>:9100']
```

## Testing
Run the parser unit tests from the project root:
```bash
python3 -m unittest discover -s tests
```

A quick sanity check can be performed with `curl`:
```bash
curl http://localhost:9100/metrics
```
You should see a plain‑text response containing the metric names and values.

## Packaging as a Single Executable (zipapp)
The exporter can be bundled into a zipapp for easy distribution:
```bash
# From the project root
python -m zipapp . -p "/usr/bin/env python3" -m "exporter:main" -c -o mini_exporter.pyz
chmod +x mini_exporter.pyz
```
Run the zipapp directly:
```bash
./mini_exporter.pyz
```
`config.json` and `exporter.log` are resolved next to the `.pyz` file itself, so keep a `config.json` alongside the archive after bundling.

## Memory Optimisation
- All imports are from the Python standard library.
- Metric values are stored in a tiny dictionary (`metrics`).
- Subprocess output is read in a streaming fashion where possible.
- The total resident set size stays well below **1 MiB** on typical Linux installations.

## License
GPL v3.0 – feel free to modify and adapt for your own monitoring stack.
