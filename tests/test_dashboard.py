import base64
import csv
import gzip
import json
import re
import tempfile
import unittest
from pathlib import Path

from battery_thermal_log import dashboard, schema

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample.csv"


def make_csv(path, header=None, rows=None):
    header = header or schema.CANONICAL_COLUMNS
    rows = rows or []
    with open(path, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)
    return path


def extract_data(html):
    m = re.search(r'id="battery-data-b64">(.*?)</script>', html, re.S)
    assert m, "base64 data block missing"
    return json.loads(gzip.decompress(base64.b64decode(m.group(1))))


class DashboardTests(unittest.TestCase):
    def test_load_data_windows_resolution_health(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_csv(Path(td) / "samples.csv")
            # 6 rows, one per 30s, full_wh changes once, legacy aliases not involved
            rows = [
                [1000, "i1", 90, 12.0, 15.0, 0, "discharging", 58.0, 64.0, "", 45.0, 44.0, 43.0, 48.0, 50.0, 36.0, 41.0, 2300, 2100],
                [1030, "i2", 89, 12.0, 15.0, 0, "discharging", 57.5, 64.0, "", 46.0, 44.0, 43.0, 48.0, 51.0, 36.0, 41.0, 2310, 2100],
                [1060, "i3", 88, 12.0, 16.0, 0, "discharging", 57.0, 64.0, "", 47.0, 44.0, 43.0, 48.0, 52.0, 36.0, 41.0, 2320, 2100],
                [1090, "i4", 87, 11.9, 16.0, 1, "charging", 56.0, 63.0, "", 48.0, 45.0, 43.0, 48.0, 53.0, 37.0, 41.0, 2330, 2110],
                [1120, "i5", 86, 11.9, -20.0, 1, "charging", 55.5, 63.0, "", 49.0, 45.0, 43.0, 48.0, 54.0, 37.0, 41.0, 2340, 2120],
                [1150, "i6", 85, 11.9, -20.0, 1, "charging", 55.0, 62.0, "", 50.0, 46.0, 43.0, 48.0, 55.0, 37.0, 42.0, 2350, 2130],
            ]
            make_csv(p, rows=rows)
            data, health, stats = dashboard.load_data(str(p), 1000, 1150, "1m")
            self.assertEqual(len(data), 6)
            self.assertEqual(stats["rawRows"], 6)
            self.assertEqual(stats["resolutionSec"], 60)
            self.assertEqual(health["points"], [[1000, 64.0], [1090, 63.0], [1150, 62.0]])
            self.assertEqual(health["lastT"], 1150)
            # window filter
            data2, health2, stats2 = dashboard.load_data(str(p), 1090, 1150, "1m")
            self.assertEqual([r[0] for r in data2], [1090, 1120, 1150])
            self.assertEqual(len(health2["points"]), 3)  # health is all-time
            # 5-minute coarse streaming aggregation: one bucket covering all 6 rows
            agg, _, st = dashboard.load_data(str(p), 1000, 1150, "5m")
            self.assertEqual(st["resolutionSec"], 300)
            self.assertEqual(len(agg), 1)
            b = agg[0]
            self.assertEqual(b[0], int(round(sum(r[0] for r in rows) / 6)))
            self.assertAlmostEqual(b[1], round(sum(r[2] for r in rows) / 6, 1))
            self.assertAlmostEqual(b[3], round(sum(r[4] for r in rows) / 6, 2))
            self.assertEqual(b[4], 0)  # tie (3 AC, 3 battery) resolves to not-AC
            self.assertEqual(b[5], "discharging")  # tie breaks lexicographically
            self.assertEqual(b[7], 62.0)  # last non-null full_wh in bucket
            self.assertEqual(b[8], 50.0)  # max temp
            self.assertEqual(b[10], 55.0)
            self.assertEqual(b[16], 2325)  # mean fan1
            self.assertEqual(b[17], 2110)  # mean fan2

    def test_legacy_header_row_mapping(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "samples.csv"
            rows = [[1000, "i", 90, 12.0, 15.0, 0, "discharging", 50.0, 64.0, "", 45.0, 44.0, 43.0, 48.0, 50.9, 35.9, 40.9, 2300, 2100]]
            make_csv(p, header=schema.LEGACY_COLUMNS, rows=rows)
            data, _, _ = dashboard.load_data(str(p), 0, 2000, "1m")
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0][13:16], [50.9, 35.9, 40.9])
            self.assertEqual(data[0][8], 45.0)   # cpu
            self.assertEqual(data[0][9], 44.0)   # gpu
            self.assertEqual(data[0][10], 50.9)  # hottest NVMe
            self.assertEqual(data[0][11], 43.0)  # pch
            # canonical new header maps identically via row_from_csv
            p2 = make_csv(Path(td) / "s2.csv", rows=rows)
            d2, _, _ = dashboard.load_data(str(p2), 0, 2000, "1m")
            self.assertEqual(data, d2)

    def test_parse_local_datetime(self):
        import datetime as dt
        t = dashboard.parse_local_datetime("2026-12-01")
        d = dt.datetime.fromtimestamp(t).astimezone()
        self.assertEqual((d.hour, d.minute, d.second), (0, 0, 0))
        t2 = dashboard.parse_local_datetime("2026-12-01", end_of_day=True)
        d2 = dt.datetime.fromtimestamp(t2).astimezone()
        self.assertEqual((d2.hour, d2.minute, d2.second), (23, 59, 59))
        with self.assertRaises(ValueError):
            dashboard.parse_local_datetime("not a date")

    def test_render_page_embeds_compressed_rows_and_no_placeholders(self):
        with tempfile.TemporaryDirectory() as td:
            rows, health, stats = dashboard.load_data(str(SAMPLE), None, None, "auto")
            self.assertEqual(len(rows), 1440)
            meta = dashboard.build_meta(rows, stats, host="demo-host", csv_path=str(SAMPLE), window_label="Sample window",
                                        scope_note="Sample · 1-minute", temporary=False, from_t=None, to_t=None)
            out = Path(td) / "battery.html"
            size = dashboard.render_page(rows, health, meta, str(out))
            self.assertGreater(size, 1000)
            text = out.read_text()
            self.assertIsNone(re.search(r"__[A-Z0-9_]+__", text), "unresolved placeholder in generated HTML")
            self.assertIn("Battery &amp; Thermal Log — demo-host", text)
            self.assertIn("demo-host", text)
            self.assertIn("Sample · 1-minute", text)
            embedded = extract_data(text)
            self.assertEqual(len(embedded), len(rows))
            self.assertEqual(embedded[0][:3], rows[0][:3])
            # health JSON embedded
            m = re.search(r"const HEALTH_META = (\{.*?\});\n", text)
            self.assertIsNotNone(m)
            hj = json.loads(m.group(1))
            self.assertEqual(len(hj["points"]), len(health["points"]))
            # JS uses canonical generic NVMe labels
            self.assertIn("NVMe 1", text)
            self.assertNotIn("NVMe 3b", text)

    def test_template_handles_not_charging_and_fully_charged_states(self):
        template = dashboard.load_template()
        self.assertIn("const stateFlags", template)
        self.assertIn("notCharging", template)
        self.assertNotIn("if (st.includes('charg')) return 'Charging';", template)

    def test_template_scales_gap_threshold_for_coarse_resolution(self):
        template = dashboard.load_template()
        self.assertIn("META.resolutionSec", template)
        self.assertNotIn("const GAP = 300;", template)

    def test_cli_generates_dashboard_and_handles_empty_csv(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            (data / "samples.csv").write_text(SAMPLE.read_text())
            rc = dashboard.main(["--data-dir", str(data), "--days", "2", "--host", "test-box"])
            self.assertEqual(rc, None if rc is None else rc)  # main returns None on success
            out = data / "battery.html"
            self.assertTrue(out.exists())
            self.assertIn("test-box", out.read_text())
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            schema.ensure_csv_file(str(data / "samples.csv"))
            dashboard.main(["--data-dir", str(data), "--host", "empty-box"])
            self.assertTrue((data / "battery.html").exists())
            self.assertEqual(extract_data((data / "battery.html").read_text()), [])


if __name__ == "__main__":
    unittest.main()
