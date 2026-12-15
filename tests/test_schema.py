import os
import tempfile
import unittest
from pathlib import Path

from battery_thermal_log import schema


class SchemaTests(unittest.TestCase):
    def test_canonical_header_and_aliases(self):
        self.assertEqual(schema.CANONICAL_COLUMNS[-5:], ["nvme_1_c", "nvme_2_c", "nvme_3_c", "fan1_rpm", "fan2_rpm"])
        row = {c: "" for c in schema.LEGACY_COLUMNS}
        row["nvme_3b_c"] = "50.5"
        row["nvme_3c_c"] = "36.0"
        row["nvme_3d_c"] = "41.0"
        self.assertEqual(schema.canonical_get(row, "nvme_1_c"), "50.5")
        self.assertEqual(schema.canonical_get(row, "nvme_2_c"), "36.0")
        self.assertEqual(schema.canonical_get(row, "nvme_3_c"), "41.0")
        row2 = {"nvme_1_c": "51.0"}
        self.assertEqual(schema.canonical_get(row2, "nvme_1_c"), "51.0")
        self.assertIsNone(schema.canonical_get(row2, "cpu_c"))

    def test_migrate_legacy_csv_creates_backup_and_preserves_rows(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "samples.csv"
            legacy = ",".join(schema.LEGACY_COLUMNS) + "\n1,iso,90,12.0,15.0,0,discharging,,,,50,48,47,48,51,36,41,2300,2100\n"
            p.write_text(legacy)
            self.assertEqual(schema.inspect_header(str(p)), "legacy")
            res = schema.migrate_csv(str(p), backup=True)
            self.assertTrue(res["migrated"])
            self.assertTrue(os.path.exists(res["backup"]))
            self.assertEqual(schema.inspect_header(str(p)), "canonical")
            lines = p.read_text().splitlines()
            self.assertEqual(lines[0], ",".join(schema.CANONICAL_COLUMNS))
            self.assertIn("nvme_1_c", lines[0])
            self.assertTrue(lines[1].startswith("1,iso,90,12.0,15.0,0,discharging,,,,"))
            # idempotent
            res2 = schema.migrate_csv(str(p))
            self.assertFalse(res2["migrated"])
            self.assertEqual(res2["status"], "canonical")
            # backup kept original legacy header
            self.assertIn("nvme_3b_c", Path(res["backup"]).read_text().splitlines()[0])

    def test_unknown_header_raises_without_modifying(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "samples.csv"
            p.write_text("a,b,c\n1,2,3\n")
            self.assertEqual(schema.inspect_header(str(p)), "unknown")
            with self.assertRaises(schema.SchemaError):
                schema.migrate_csv(str(p))
            self.assertEqual(p.read_text(), "a,b,c\n1,2,3\n")

    def test_ensure_csv_file_and_row_count(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "nested" / "samples.csv"
            self.assertTrue(schema.ensure_csv_file(str(p)))
            self.assertEqual(p.read_text(), schema.HEADER)
            self.assertFalse(schema.ensure_csv_file(str(p)))
            self.assertEqual(schema.csv_row_count(str(p)), 0)
            with open(p, "a") as f:
                f.write("1,a\n2,b\n")
            self.assertEqual(schema.csv_row_count(str(p)), 2)
            self.assertEqual(schema.csv_row_count(str(Path(td) / "missing.csv")), 0)


if __name__ == "__main__":
    unittest.main()
