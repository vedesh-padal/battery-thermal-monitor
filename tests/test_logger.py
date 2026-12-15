import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from battery_thermal_log import logger, schema
from battery_thermal_log.logger import log_once
from battery_thermal_log.providers.base import BaseProvider, RawSample


class FakeProvider(BaseProvider):
    name = "fake"

    def __init__(self, sample=None, boot="boot-1", clean=True):
        super().__init__()
        self.sample = sample or RawSample(
            soc=80, volts=12.0, ac=0, state="discharging", energy_wh=50.0, full_wh=64.0,
            temps={k: 45.0 for k in ("cpu_c", "gpu_c", "pch_c", "wifi_c", "nvme_1_c", "nvme_2_c", "nvme_3_c")},
            fans={"fan1_rpm": 2300, "fan2_rpm": 2100},
        )
        self._boot = boot
        self._clean = clean

    def read(self):
        return self.sample

    def boot_id(self):
        return self._boot

    def prev_boot_clean(self):
        return self._clean


class LoggerTests(unittest.TestCase):
    def test_append_and_watts(self):
        with tempfile.TemporaryDirectory() as td:
            p = FakeProvider()
            t0 = dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
            r1 = log_once(p, td, now=t0)
            self.assertTrue(r1["written"])
            csvp = Path(td) / "samples.csv"
            lines = csvp.read_text().splitlines()
            self.assertEqual(lines[0], ",".join(schema.CANONICAL_COLUMNS))
            self.assertEqual(len(lines), 2)
            self.assertIn(",80,12.000,,0,discharging,50.000,64.000,,45.0,45.0,45.0,45.0,45.0,45.0,45.0,2300,2100", lines[1])
            # first sample has no previous energy -> watts blank
            cols = lines[1].split(",")
            self.assertEqual(cols[4], "")
            # less than 20 seconds later: skipped
            r2 = log_once(p, td, now=t0 + dt.timedelta(seconds=10))
            self.assertFalse(r2["written"])
            self.assertIn("20 seconds", r2["reason"])
            # 70 seconds later: watts computed from energy delta 50 -> 49
            p.sample.energy_wh = 49.0
            r3 = log_once(p, td, now=t0 + dt.timedelta(seconds=70))
            self.assertTrue(r3["written"])
            self.assertAlmostEqual(r3["watts"], 1.0 / (70.0 / 3600.0), places=3)
            lines = csvp.read_text().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[2].split(",")[4], "51.43")

    def test_boot_events(self):
        with tempfile.TemporaryDirectory() as td:
            p = FakeProvider(boot="boot-1")
            t0 = dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
            log_once(p, td, now=t0)
            # same boot 60s later -> no event
            p.sample.energy_wh = 49.8
            r = log_once(p, td, now=t0 + dt.timedelta(seconds=60))
            self.assertEqual(r["event"], "")
            # new boot followed by unclean shutdown -> event mark, no watts
            p._boot = "boot-2"
            p._clean = False
            p.sample.energy_wh = 40.0
            r = log_once(p, td, now=t0 + dt.timedelta(seconds=120))
            self.assertTrue(r["written"])
            self.assertEqual(r["event"], "boot_unclean")
            self.assertIsNone(r["watts"])
            state = json.loads((Path(td) / "state.json").read_text())
            self.assertEqual(state["boot_index"], 2)
            self.assertEqual(state["boot_id"], "boot-2")
            # clean boot
            p._boot = "boot-3"
            p._clean = True
            p.sample.energy_wh = 41.0
            r = log_once(p, td, now=t0 + dt.timedelta(seconds=180))
            self.assertEqual(r["event"], "boot_clean")

    def test_legacy_csv_migrates_on_log(self):
        with tempfile.TemporaryDirectory() as td:
            csvp = Path(td) / "samples.csv"
            csvp.write_text(",".join(schema.LEGACY_COLUMNS) + "\n1,iso,90,12,15,0,discharging,,,,50,48,47,48,51,36,41,2300,2100\n")
            p = FakeProvider()
            r = log_once(p, td, now=dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc))
            self.assertTrue(r["written"])
            self.assertEqual(schema.inspect_header(str(csvp)), "canonical")
            self.assertEqual(len(list(Path(td).glob("samples.csv.pre-v2-*.bak"))), 1)
            self.assertEqual(len(csvp.read_text().splitlines()), 3)

    def test_unknown_header_raises(self):
        with tempfile.TemporaryDirectory() as td:
            csvp = Path(td) / "samples.csv"
            csvp.write_text("weird,header\n1,2\n")
            with self.assertRaises(schema.SchemaError):
                log_once(FakeProvider(), td, now=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc))
            self.assertEqual(csvp.read_text(), "weird,header\n1,2\n")

    def test_empty_sample_skipped_and_partial_line_repaired(self):
        with tempfile.TemporaryDirectory() as td:
            empty = FakeProvider(sample=RawSample())
            r = log_once(empty, td, now=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc))
            self.assertFalse(r["written"])
            self.assertIn("no readable", r["reason"])
            self.assertFalse((Path(td) / "samples.csv").exists())
        with tempfile.TemporaryDirectory() as td:
            csvp = Path(td) / "samples.csv"
            csvp.write_text(schema.HEADER + "999,partial-without-newline")
            r = log_once(FakeProvider(), td, now=dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc))
            self.assertTrue(r["written"])
            lines = csvp.read_text().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[1], "999,partial-without-newline")
            self.assertTrue(lines[2].startswith("1796"))

    def test_concurrent_runs_write_only_one_sample(self):
        with tempfile.TemporaryDirectory() as td:
            barrier = threading.Barrier(2)

            class SyncProvider(FakeProvider):
                def read(self):
                    barrier.wait(timeout=5)
                    return self.sample

            t0 = dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
            results = []
            errors = []

            def run():
                try:
                    results.append(log_once(SyncProvider(), td, now=t0))
                except Exception as exc:  # pragma: no cover - diagnostic
                    errors.append(exc)

            orig_load_state = logger._load_state

            def slow_load_state(path):
                time.sleep(0.15)
                return orig_load_state(path)

            threads = [threading.Thread(target=run) for _ in range(2)]
            with mock.patch.object(logger, "_load_state", side_effect=slow_load_state):
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=10)
            self.assertFalse(errors)
            for th in threads:
                self.assertFalse(th.is_alive())
            lines = (Path(td) / "samples.csv").read_text().splitlines()
            self.assertEqual(len(lines), 2)  # header + one data row
            self.assertEqual(sum(1 for r in results if r["written"]), 1)
            self.assertEqual(sum(1 for r in results if not r["written"]), 1)

    def test_corrupt_state_is_tolerated(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "state.json").write_text("{not json")
            r = log_once(FakeProvider(), td, now=dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc))
            self.assertTrue(r["written"])
            state = json.loads((Path(td) / "state.json").read_text())
            self.assertIn("last_epoch", state)


if __name__ == "__main__":
    unittest.main()
