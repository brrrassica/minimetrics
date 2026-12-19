import io
import http.server
import json
import math
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

import exporter


class CommandOutputParsingTests(unittest.TestCase):
    @patch("exporter.run_cmd")
    def test_read_and_write_on_shared_iotop_line(self, run_cmd):
        run_cmd.return_value = (
            "Total DISK READ: 5.00 B/s | Total DISK WRITE: 1.00 B/s\n"
        )

        read, write = exporter.disk_io()

        self.assertAlmostEqual(read, 5 / (1024 * 1024))
        self.assertAlmostEqual(write, 1 / (1024 * 1024))

    @patch("exporter.run_cmd")
    def test_iotop_units_are_normalized(self, run_cmd):
        run_cmd.return_value = (
            "Total DISK READ: 2.00 M/s | Total DISK WRITE: 1.00 K/s\n"
        )

        read, write = exporter.disk_io()

        self.assertAlmostEqual(read, 2.0)
        self.assertAlmostEqual(write, 1 / 1024)
        self.assertAlmostEqual(
            exporter.parse_iotop_rate("Total DISK WRITE: 3.00 G/s", "Total DISK WRITE:"),
            3 * 1024 ** 3,
        )

    @patch("exporter.run_cmd")
    def test_cpu_idle_with_trailing_comma(self, run_cmd):
        run_cmd.return_value = (
            "%Cpu(s):  1.0 us,  0.5 sy,  0.0 ni, 98.5 id,  0.0 wa\n"
        )

        self.assertAlmostEqual(exporter.cpu_usage(), 1.5)

    @patch("exporter.run_cmd")
    def test_cpu_idle_without_punctuation(self, run_cmd):
        run_cmd.return_value = "%Cpu(s):  2.0 us, 98.0 id\n"

        self.assertAlmostEqual(exporter.cpu_usage(), 2.0)

    @patch("exporter.run_cmd")
    def test_cpu_usage_uses_last_of_two_iterations(self, run_cmd):
        # procps-ng's first batch frame averages since boot; only the last
        # frame reflects current utilization.
        run_cmd.return_value = (
            "%Cpu(s):  0.5 us,  0.5 sy, 99.0 id\n"
            "Tasks: 386 total\n"
            "%Cpu(s): 70.0 us, 10.0 sy, 20.0 id\n"
        )

        self.assertAlmostEqual(exporter.cpu_usage(), 80.0)

    @patch("exporter.run_cmd")
    def test_cpu_usage_nan_without_cpu_line(self, run_cmd):
        run_cmd.return_value = "top: failed tty get\n"

        self.assertTrue(math.isnan(exporter.cpu_usage()))

    @patch("exporter.run_cmd")
    def test_temperature_parses_coretemp_package_line(self, run_cmd):
        run_cmd.return_value = (
            "coretemp-isa-0000\n"
            "Adapter: ISA adapter\n"
            "Package id 0:  +45.0°C  (high = +84.0°C, crit = +100.0°C)\n"
            "Core 0:        +43.0°C  (high = +84.0°C, crit = +100.0°C)\n"
            "Core 1:        +47.0°C  (high = +84.0°C, crit = +100.0°C)\n"
        )

        self.assertAlmostEqual(exporter.temperature(), 45.0)

    @patch("exporter.run_cmd")
    def test_temperature_parses_k10temp_lines_without_temp_label(self, run_cmd):
        run_cmd.return_value = "k10temp-pci-00c3\nAdapter: PCI adapter\nTdie: +52.5°C\nTctl: +72.5°C\n"

        self.assertAlmostEqual(exporter.temperature(), 62.5)

    @patch("exporter.run_cmd")
    def test_temperature_still_parses_temp1_line(self, run_cmd):
        run_cmd.return_value = (
            "acpitz-acpi-0\nAdapter: ACPI interface\ntemp1: +31.0°C\n"
        )

        self.assertAlmostEqual(exporter.temperature(), 31.0)

    @patch("exporter.run_cmd")
    def test_network_dropped_packets_sums_rx_and_tx_drops(self, run_cmd):
        run_cmd.return_value = (
            "Inter-|   Receive                        "
            "|                    Transmit\n"
            " face |bytes    packets errs drop fifo "
            "|colls  carrier  condensed  drop fifo\n"
            "  eth0: 1000 10 0 2 0 0 0 0 0 0 0 3 0\n"
        )

        self.assertEqual(exporter.network_dropped_packets(), 5)

    @patch("exporter.run_cmd")
    def test_process_count_ignores_ps_header(self, run_cmd):
        run_cmd.return_value = "386\n"

        self.assertEqual(exporter.process_count(), 386)
        run_cmd.assert_called_once_with("ps -e --no-headers | wc -l")

    @patch("exporter.run_cmd")
    def test_process_count_returns_error_sentinel_for_bad_output(self, run_cmd):
        for output in ("", " \n", "not-a-number\n", "0\n"):
            with self.subTest(output=output):
                run_cmd.return_value = output
                self.assertEqual(exporter.process_count(), -1)

    DF_HEADER = "Filesystem Type 1B-blocks Used Available Use% Mounted on"

    @patch("exporter.run_cmd")
    def test_df_wrapped_long_device_name_is_joined(self, run_cmd):
        # GNU df wraps device names longer than the Filesystem column onto
        # their own line; the stats follow on the next line.
        run_cmd.return_value = (
            self.DF_HEADER + "\n"
            "/dev/mapper/vg--very--long--name\n"
            "           ext4 100000 25000 75000 25% /\n"
            "/dev/sda1 ext4 200000 50000 150000 25% /boot\n"
        )

        usage = exporter.per_device_filesystem_usage()
        self.assertEqual(
            usage,
            {"/dev/mapper/vg--very--long--name": 25.0, "/dev/sda1": 25.0},
        )
        self.assertAlmostEqual(exporter.filesystem_usage(), 25.0)

    @patch("exporter.run_cmd")
    def test_df_filters_pseudo_filesystems_by_type_not_device_name(self, run_cmd):
        # /dev/loop0's name contains no pseudo-fs substring but its squashfs
        # type marks it as a read-only snap mount that must not be counted.
        run_cmd.return_value = (
            self.DF_HEADER + "\n"
            "/dev/loop0 squashfs 40000 40000 0 100% /snap/core20\n"
            "tmpfs tmpfs 100000 0 100000 0% /run\n"
            "overlay overlay 100000 50000 50000 50% /var/lib/docker/overlay2/x/merged\n"
            "/dev/sdb1 ext4 100000 10000 90000 10% /data\n"
        )

        self.assertEqual(exporter.per_device_filesystem_usage(), {"/dev/sdb1": 10.0})
        self.assertAlmostEqual(exporter.filesystem_usage(), 10.0)

    @patch("exporter.run_cmd")
    def test_df_keeps_rows_with_spaces_in_mount_point(self, run_cmd):
        run_cmd.return_value = (
            self.DF_HEADER + "\n"
            "/dev/sdc1 ext4 200000 50000 150000 25% /mnt/backup drive\n"
        )

        self.assertEqual(exporter.per_device_filesystem_usage(), {"/dev/sdc1": 25.0})
        self.assertAlmostEqual(exporter.filesystem_usage(), 25.0)

    @patch("exporter.run_cmd")
    def test_df_joins_wrapped_device_with_spaced_mount_point(self, run_cmd):
        run_cmd.return_value = (
            self.DF_HEADER + "\n"
            "/dev/mapper/vg--data\n"
            "                     ext4 100000 25000 75000 25% /mnt/my data\n"
        )

        self.assertEqual(
            exporter.per_device_filesystem_usage(),
            {"/dev/mapper/vg--data": 25.0},
        )

    def test_sanitize_device_name_is_reversible_and_injective(self):
        cases = {
            "/dev/sda1": "sda1",
            "/dev/foo-bar": "foo_2Dbar",
            "/dev/foo_bar": "foo_5Fbar",
            "/dev/mapper/vg--lv": "mapper_2Fvg_2D_2Dlv",
            "/dev/mapper/vg-lv": "mapper_2Fvg_2Dlv",
        }
        for device, encoded in cases.items():
            self.assertEqual(exporter.sanitize_device_name(device), encoded)

        def decode(name):
            raw = bytearray()
            i = 0
            while i < len(name):
                if name[i] == "_":
                    raw.append(int(name[i + 1:i + 3], 16))
                    i += 3
                else:
                    raw.extend(name[i].encode())
                    i += 1
            return raw.decode("utf-8")

        for device, encoded in cases.items():
            # The /dev/ prefix is dropped by design before encoding.
            self.assertEqual(decode(encoded), device[len('/dev/'):])
        self.assertEqual(len(set(cases.values())), len(cases))


class SmartHealthTests(unittest.TestCase):
    """smart_health() must not report PASSED when smartctl cannot run."""

    def _health(self, rc, out):
        with patch("exporter.run_cmd", return_value="sda\n") as lsblk, \
             patch("exporter.run_cmd_checked", return_value=(rc, out)) as smartctl:
            result = exporter.smart_health()
        return result, lsblk, smartctl

    @patch("exporter.run_cmd", return_value="")
    def test_no_disk_list_reports_unknown(self, run_cmd):
        self.assertEqual(exporter.smart_health(), -1)

    def test_smartctl_producing_no_output_reports_unknown(self):
        # smartctl missing/timed out: rc None and empty stdout
        result, _, smartctl = self._health(None, "")
        self.assertEqual(result, -1)
        smartctl.assert_called_once_with("smartctl -a /dev/sda")

    def test_smartctl_permission_denied_reports_unknown(self):
        # smartctl ran but could not query the device (no "SMART support is:" line)
        out = (
            "smartctl 7.2 2020-12-30 r5155\n"
            "/dev/sda: Permission denied\n"
        )
        self.assertEqual(self._health(2, out)[0], -1)

    def test_all_disks_unsupported_reports_na(self):
        # Nothing was actually assessed, so this must not be a false PASSED.
        out = "SMART support is: Unavailable - Device lacks SMART capability\n"
        self.assertEqual(self._health(0, out)[0], -1)

    def test_unsupported_disk_is_ignored_when_another_passes(self):
        outputs = {
            "/dev/sda": (0, "SMART support is: Unavailable - Device lacks SMART capability\n"),
            "/dev/sdb": (0, "SMART overall-health self-assessment test result: PASSED\n"),
        }
        with patch("exporter.run_cmd", return_value="sda\nsdb\n"), \
             patch("exporter.run_cmd_checked", side_effect=lambda cmd: outputs[cmd.split()[-1]]):
            self.assertEqual(exporter.smart_health(), 1)

    def test_nvme_health_is_read_without_ata_support_line(self):
        out = (
            "SMART/Health Information (NVMe Log 0x02)\n"
            "SMART overall-health self-assessment test result: PASSED\n"
        )
        self.assertEqual(self._health(0, out)[0], 1)

    def test_nvme_failing_health_is_reported(self):
        out = "SMART overall-health self-assessment test result: FAILED!\n"
        self.assertEqual(self._health(4, out)[0], 0)

    def test_unrecognized_health_result_reports_na(self):
        out = "SMART overall-health self-assessment test result: UNKNOWN!\n"
        self.assertEqual(self._health(0, out)[0], -1)

    def test_available_smart_without_health_line_reports_unknown(self):
        out = "SMART support is: Available - device has SMART capability\n"
        self.assertEqual(self._health(0, out)[0], -1)

    def test_failing_health_is_reported(self):
        out = (
            "SMART support is: Available - device has SMART capability\n"
            "SMART overall-health self-assessment test result: FAILED!\n"
        )
        self.assertEqual(self._health(8, out)[0], 0)

    def test_passing_health_returns_passed(self):
        out = (
            "SMART support is: Available - device has SMART capability\n"
            "SMART overall-health self-assessment test result: PASSED\n"
        )
        self.assertEqual(self._health(0, out)[0], 1)

    @patch("exporter.run_cmd_checked", return_value=(0, ""))
    def test_loop_devices_are_skipped(self, run_cmd_checked):
        with patch("exporter.run_cmd", return_value="loop0\nloop1\nsda\n"):
            self.assertEqual(exporter.smart_health(), -1)
        run_cmd_checked.assert_called_once_with("smartctl -a /dev/sda")


class MetricsStateTests(unittest.TestCase):
    @staticmethod
    def collector_patches(**overrides):
        patches = {
            "load_config": lambda: {"mode": "vm", "interval": 15},
            "cpu_usage": lambda: 10.0,
            "memory_usage": lambda: 20.0,
            "disk_io": lambda: (1.0, 2.0),
            "network_io": lambda: (3.0, 4.0),
            "process_count": lambda: 5,
            "_block_filesystem_stats": lambda: [],
            "swap_usage_percent": lambda: 7.0,
            "network_dropped_packets": lambda: 8,
        }
        patches.update(overrides)
        return patches

    def setUp(self):
        self.original_metrics = dict(exporter.metrics)
        self.original_last_success_ts = exporter.last_success_ts
        self.original_collection_interval = exporter.collection_interval
        exporter.metrics.clear()

    def tearDown(self):
        exporter.metrics.clear()
        exporter.metrics.update(self.original_metrics)
        exporter.last_success_ts = self.original_last_success_ts
        exporter.collection_interval = self.original_collection_interval

    def test_snapshot_is_detached_from_live_metrics(self):
        exporter.metrics["cpu_usage_percent"] = 1.0
        snapshot = exporter.get_metrics_snapshot()

        exporter.metrics["memory_usage_percent"] = 2.0

        self.assertEqual(snapshot, {"cpu_usage_percent": 1.0})

    def test_get_snapshot_and_freshness_reads_all_three_atomically(self):
        exporter.metrics["cpu_usage_percent"] = 3.0
        exporter.last_success_ts = 123.0
        exporter.collection_interval = 7.0

        snapshot, last_success, interval = exporter.get_snapshot_and_freshness()

        self.assertEqual(snapshot, {"cpu_usage_percent": 3.0})
        self.assertEqual(last_success, 123.0)
        self.assertEqual(interval, 7.0)

    def test_collect_returns_and_publishes_loaded_interval(self):
        patches = self.collector_patches(load_config=lambda: {"mode": "vm", "interval": 42})

        with patch.multiple("exporter", **patches):
            result = exporter.collect()

        self.assertEqual(result, 42)
        self.assertEqual(exporter.collection_interval, 42)

    def test_collect_failure_returns_no_interval(self):
        with patch("exporter.load_config", side_effect=RuntimeError("corrupted config")):
            self.assertIsNone(exporter.collect())

    def test_collect_publishes_complete_metrics_and_prunes_stale_devices(self):
        patches = self.collector_patches(
            _block_filesystem_stats=lambda: [("/dev/sda1", "ext4", 100, 50)]
        )
        exporter.metrics["filesystem_usage_percent_dev_sda9"] = 99.0

        with patch.multiple("exporter", **patches):
            exporter.collect()

        self.assertNotIn("filesystem_usage_percent_dev_sda9", exporter.metrics)
        self.assertEqual(exporter.metrics["filesystem_usage_percent_sda1"], 50.0)
        self.assertEqual(exporter.metrics["filesystem_usage_percent"], 50.0)
        self.assertEqual(exporter.metrics["cpu_usage_percent"], 10.0)
        self.assertEqual(exporter.metrics["process_count"], 5)

    def test_collect_omits_process_count_when_unavailable(self):
        with patch.multiple(
            "exporter", **self.collector_patches(process_count=lambda: -1)
        ):
            exporter.collect()

        self.assertNotIn("process_count", exporter.metrics)

    def test_collect_omits_temperature_in_vm_mode(self):
        # VM mode skips hardware-specific metrics; a fabricated 0.0°C must
        # not be exported, while smart_health_status keeps its -1 sentinel.
        with patch.multiple("exporter", **self.collector_patches()):
            exporter.collect()

        self.assertNotIn("temperature_celsius", exporter.metrics)
        self.assertEqual(exporter.metrics["smart_health_status"], -1)

    def test_collect_uses_one_df_snapshot_for_both_filesystem_metrics(self):
        stats_mock = Mock(return_value=[("/dev/sda1", "ext4", 100, 25)])

        with patch.multiple(
            "exporter", **self.collector_patches(_block_filesystem_stats=stats_mock)
        ):
            exporter.collect()

        stats_mock.assert_called_once_with()
        self.assertEqual(exporter.metrics["filesystem_usage_percent"], 25.0)
        self.assertEqual(exporter.metrics["filesystem_usage_percent_sda1"], 25.0)

    def test_collect_keeps_colliding_device_names_distinct(self):
        # /dev/foo-bar and /dev/foo_bar both collapsed to dev_foo_bar before;
        # the reversible encoding must keep them as separate metric keys.
        patches = self.collector_patches(
            _block_filesystem_stats=lambda: [
                ("/dev/foo-bar", "ext4", 100, 10),
                ("/dev/foo_bar", "ext4", 100, 20),
            ]
        )

        with patch.multiple("exporter", **patches):
            exporter.collect()

        self.assertEqual(exporter.metrics["filesystem_usage_percent_foo_2Dbar"], 10.0)
        self.assertEqual(exporter.metrics["filesystem_usage_percent_foo_5Fbar"], 20.0)

    def test_collect_exports_disk_rates_as_gauges(self):
        with patch.multiple("exporter", **self.collector_patches()):
            exporter.collect()

        self.assertIn("disk_read_megabytes_per_second", exporter.metrics)
        self.assertIn("disk_write_megabytes_per_second", exporter.metrics)
        self.assertNotIn("disk_read_megabytes_total", exporter.metrics)
        self.assertNotIn("disk_write_megabytes_total", exporter.metrics)
        self.assertEqual(exporter.metrics["disk_read_megabytes_per_second"], 1.0)
        self.assertEqual(exporter.metrics["disk_write_megabytes_per_second"], 2.0)

    def test_collect_updates_last_success_timestamp(self):
        before = time.time()

        with patch.multiple("exporter", **self.collector_patches()):
            exporter.collect()

        self.assertGreaterEqual(exporter.last_success_ts, before)

    def test_collect_failure_keeps_last_good_metrics_and_timestamp(self):
        with patch.multiple("exporter", **self.collector_patches()):
            exporter.collect()
        last_good = dict(exporter.metrics)
        last_ts = exporter.last_success_ts

        with patch(
            "exporter.load_config", side_effect=RuntimeError("corrupted config")
        ):
            exporter.collect()

        self.assertEqual(exporter.metrics, last_good)
        self.assertEqual(exporter.last_success_ts, last_ts)

    def test_collect_does_not_publish_partial_metrics(self):
        observed = {}

        def late_collector():
            observed["during_collection"] = dict(exporter.metrics)
            return 7.0

        with patch.multiple("exporter", **self.collector_patches(swap_usage_percent=late_collector)):
            exporter.collect()

        self.assertEqual(observed["during_collection"], {})
        self.assertEqual(exporter.metrics["swap_usage_percent"], 7.0)

    def test_do_get_renders_metric_snapshot(self):
        exporter.metrics["cpu_usage_percent"] = 1.0
        exporter.last_success_ts = time.time()
        handler = type(
            "Handler",
            (),
            {
                "path": "/metrics",
                "wfile": io.BytesIO(),
                "send_response": lambda self, code: setattr(self, "status", code),
                "send_header": lambda self, key, value: None,
                "end_headers": lambda self: None,
            },
        )()

        exporter.MetricsHandler.do_GET(handler)

        self.assertEqual(handler.status, 200)
        self.assertIn(b"cpu_usage_percent 1.000", handler.wfile.getvalue())
        self.assertIn(b"exporter_last_collection_timestamp", handler.wfile.getvalue())

    def test_do_get_serves_503_before_first_successful_collection(self):
        exporter.metrics["cpu_usage_percent"] = 1.0
        exporter.last_success_ts = 0.0
        handler = self._make_handler()

        exporter.MetricsHandler.do_GET(handler)

        self.assertEqual(handler.status, 503)
        self.assertEqual(handler.wfile.getvalue(), b"")

    def test_do_get_serves_503_when_collection_is_stale(self):
        exporter.metrics["cpu_usage_percent"] = 1.0
        exporter.last_success_ts = time.time() - (
            exporter.collection_interval * exporter.MAX_STALE_INTERVALS + 60
        )
        handler = self._make_handler()

        exporter.MetricsHandler.do_GET(handler)

        self.assertEqual(handler.status, 503)
        self.assertEqual(handler.wfile.getvalue(), b"")

    def test_do_get_does_not_send_500_after_committed_response(self):
        exporter.metrics["cpu_usage_percent"] = 1.0
        exporter.last_success_ts = time.time()
        responses = []

        class BrokenWriter:
            def write(self, data):
                raise BrokenPipeError("client went away")

        handler = type(
            "Handler",
            (),
            {
                "path": "/metrics",
                "wfile": BrokenWriter(),
                "send_response": lambda self, code: responses.append(code),
                "send_header": lambda self, key, value: None,
                "end_headers": lambda self: None,
            },
        )()

        exporter.MetricsHandler.do_GET(handler)

        self.assertEqual(responses, [200])

    def test_do_get_sends_500_when_nothing_was_committed(self):
        responses = []
        handler = type(
            "Handler",
            (),
            {
                "path": "/metrics",
                "wfile": io.BytesIO(),
                "send_response": lambda self, code: responses.append(code),
                "send_error": lambda self, code: responses.append(("error", code)),
                "send_header": lambda self, key, value: None,
                "end_headers": lambda self: None,
            },
        )()

        with patch(
            "exporter.get_snapshot_and_freshness",
            side_effect=RuntimeError("boom"),
        ):
            exporter.MetricsHandler.do_GET(handler)

        self.assertEqual(responses, [("error", 500)])

    def _make_handler(self):
        return type(
            "Handler",
            (),
            {
                "path": "/metrics",
                "wfile": io.BytesIO(),
                "send_response": lambda self, code: setattr(self, "status", code),
                "send_header": lambda self, key, value: None,
                "end_headers": lambda self: None,
            },
        )()


class LoadConfigValidationTests(unittest.TestCase):
    """load_config() must coerce/validate interval and port like it does mode."""

    def _load(self, config):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(config, f)
            path = f.name
        try:
            with patch.object(exporter, "CONFIG_PATH", path):
                return exporter.load_config()
        finally:
            os.unlink(path)

    def test_invalid_interval_falls_back_to_default(self):
        for bad in (0, -5, "15abc", None, True):
            with self.subTest(interval=bad):
                cfg = self._load({"interval": bad})
                self.assertEqual(cfg["interval"], exporter.DEFAULT_CONFIG["interval"])

    def test_non_finite_interval_falls_back_to_default(self):
        # JSON accepts Infinity/NaN, and float() accepts "inf"/"nan"; none of
        # them are usable by time.sleep() or the staleness gate.
        for bad in (float("inf"), float("-inf"), float("nan"), "inf", "nan"):
            with self.subTest(interval=bad):
                cfg = self._load({"interval": bad})
                self.assertEqual(cfg["interval"], exporter.DEFAULT_CONFIG["interval"])

    def test_valid_interval_values_are_kept(self):
        self.assertEqual(self._load({"interval": 15})["interval"], 15)
        self.assertEqual(self._load({"interval": "30"})["interval"], 30.0)
        self.assertEqual(self._load({"interval": 2.5})["interval"], 2.5)

    def test_invalid_port_falls_back_to_default(self):
        for bad in (0, 99999, 65536, -1, "http", None, True):
            with self.subTest(port=bad):
                cfg = self._load({"port": bad})
                self.assertEqual(cfg["port"], exporter.DEFAULT_CONFIG["port"])

    def test_valid_port_values_are_coerced_or_kept(self):
        self.assertEqual(self._load({"port": 9100})["port"], 9100)
        self.assertEqual(self._load({"port": "9200"})["port"], 9200)
        self.assertEqual(self._load({"port": 9300.0})["port"], 9300)


class HTTPServerTests(unittest.TestCase):
    def setUp(self):
        self.original_last_success_ts = exporter.last_success_ts

    def tearDown(self):
        exporter.last_success_ts = self.original_last_success_ts

    def test_metrics_handler_has_socket_timeout(self):
        self.assertEqual(exporter.MetricsHandler.timeout, 30)

    def test_scrape_returns_503_before_first_successful_collection(self):
        exporter.last_success_ts = 0.0
        httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), exporter.MetricsHandler
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_address[1]}/metrics"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url)
            self.assertEqual(ctx.exception.code, 503)
        finally:
            httpd.shutdown()
            httpd.server_close()


class FailureSentinelTests(unittest.TestCase):
    """Failed collection must export NaN (or be omitted), never a fake 0.0.

    A missing/timed-out command or unparseable output otherwise produces
    healthy-looking zero values indistinguishable from an idle machine.
    """

    @patch("exporter.run_cmd", return_value="")
    def test_cpu_usage_nan_when_top_unavailable(self, _run_cmd):
        self.assertTrue(math.isnan(exporter.cpu_usage()))

    @patch("exporter.run_cmd", return_value="")
    def test_memory_usage_nan_when_free_unavailable(self, _run_cmd):
        self.assertTrue(math.isnan(exporter.memory_usage()))

    @patch("exporter.run_cmd", return_value="")
    def test_swap_usage_nan_when_free_unavailable(self, _run_cmd):
        self.assertTrue(math.isnan(exporter.swap_usage_percent()))

    @patch("exporter.run_cmd", return_value="")
    def test_temperature_nan_when_sensors_unavailable(self, _run_cmd):
        self.assertTrue(math.isnan(exporter.temperature()))

    @patch("exporter.run_cmd", return_value="")
    def test_disk_io_nan_when_iotop_unavailable(self, _run_cmd):
        read, write = exporter.disk_io()
        self.assertTrue(math.isnan(read))
        self.assertTrue(math.isnan(write))

    @patch("exporter.run_cmd", return_value="")
    def test_network_io_nan_when_proc_net_dev_unavailable(self, _run_cmd):
        recv, trans = exporter.network_io()
        self.assertTrue(math.isnan(recv))
        self.assertTrue(math.isnan(trans))

    @patch("exporter.run_cmd", return_value="")
    def test_network_dropped_packets_nan_when_proc_net_dev_unavailable(self, _run_cmd):
        self.assertTrue(math.isnan(exporter.network_dropped_packets()))

    def test_filesystem_usage_nan_when_collection_raises(self):
        with patch("exporter._block_filesystem_stats", side_effect=OSError("df failed")):
            self.assertTrue(math.isnan(exporter.filesystem_usage()))

    @patch("exporter.run_cmd", return_value="")
    def test_do_get_renders_nan_for_failed_collection(self, _run_cmd):
        exporter.metrics["cpu_usage_percent"] = exporter.cpu_usage()
        exporter.last_success_ts = time.time()
        handler = type(
            "Handler",
            (),
            {
                "path": "/metrics",
                "wfile": io.BytesIO(),
                "send_response": lambda self, code: setattr(self, "status", code),
                "send_header": lambda self, key, value: None,
                "end_headers": lambda self: None,
            },
        )()

        exporter.MetricsHandler.do_GET(handler)

        self.assertEqual(handler.status, 200)
        self.assertIn(b"cpu_usage_percent nan", handler.wfile.getvalue())


if __name__ == "__main__":
    unittest.main()
