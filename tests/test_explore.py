import datetime as dt
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from battery_thermal_log import dashboard, explore as ex

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample.csv"
REF = dt.datetime(2026, 12, 15, 23, 50).astimezone()


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S")


class PhraseTests(unittest.TestCase):
    def check(self, phrase, start, end, swapped=False):
        r = ex.parse_phrase(phrase, REF)
        self.assertEqual(iso(r["from"]), start, phrase)
        self.assertEqual(iso(r["to"]), end, phrase)
        self.assertEqual(r["swapped"], swapped, phrase)

    def test_examples_and_relative(self):
        self.check("yesterday", "2026-12-14 00:00:00", "2026-12-14 23:59:59")
        self.check("today", "2026-12-15 00:00:00", "2026-12-15 23:50:00")
        self.check("last 3 days", "2026-12-12 23:50:00", "2026-12-15 23:50:00")
        self.check("last 2 weeks", "2026-12-01 23:50:00", "2026-12-15 23:50:00")
        self.check("last 24 hours", "2026-12-14 23:50:00", "2026-12-15 23:50:00")
        self.check("last month", "2026-11-01 00:00:00", "2026-11-30 23:59:59")
        self.check("this month", "2026-12-01 00:00:00", "2026-12-15 23:50:00")
        self.check("last week", "2026-12-07 00:00:00", "2026-12-13 23:59:59")
        self.check("December", "2026-12-01 00:00:00", "2026-12-31 23:59:59")
        self.check("Nov", "2026-11-01 00:00:00", "2026-11-30 23:59:59")
        self.check("Nov 2026", "2026-11-01 00:00:00", "2026-11-30 23:59:59")
        self.check("1 Dec to 5 Dec", "2026-12-01 00:00:00", "2026-12-05 23:59:59")
        self.check("Dec 1–5", "2026-12-01 00:00:00", "2026-12-05 23:59:59")
        self.check("2026-11-20..2026-11-25", "2026-11-20 00:00:00", "2026-11-25 23:59:59")
        self.check("14 Dec 22:00 to 15 Dec 06:00", "2026-12-14 22:00:00", "2026-12-15 06:00:00")
        self.check("14 Dec 22:00 to 06:00", "2026-12-14 22:00:00", "2026-12-15 06:00:00")
        self.check("overnight 14 Dec", "2026-12-14 22:00:00", "2026-12-15 06:00:00")
        self.check("Dec 30 to Jan 2", "2026-12-30 00:00:00", "2027-01-02 23:59:59")
        self.check("1 Dec 2026 to 5 Dec 2026", "2026-12-01 00:00:00", "2026-12-05 23:59:59")
        self.check("5 Dec to 1 Dec", "2026-12-01 00:00:00", "2026-12-05 23:59:59", swapped=True)
        r = ex.parse_phrase("all", REF)
        self.assertIsNone(r["from"])
        self.assertIsNone(r["to"])

    def test_invalid_phrases_raise_clean_errors(self):
        for bad in ("blah blah", "32 Dec", "Feb 30", "2026-13-01", "14 Dec 25:00", "lol", "", "Dec 1 to", "1 Dec to 5", "wat"):
            if bad == "1 Dec to 5":
                # supported: end day inherits the month
                r = ex.parse_phrase(bad, REF)
                self.assertEqual(iso(r["to"]), "2026-12-05 23:59:59")
                continue
            with self.assertRaises(ex.PhraseError, msg=bad):
                ex.parse_phrase(bad, REF)
        with self.assertRaises(ex.HelpRequested):
            ex.parse_phrase("?", REF)
        with self.assertRaises(ex.HelpRequested):
            ex.parse_phrase("h", REF)

    def test_explicit_dt(self):
        d = ex.parse_explicit_dt("2026-12-01", REF, end_of_day=True)
        self.assertEqual((d.hour, d.minute, d.second), (23, 59, 59))
        d = ex.parse_explicit_dt("1 Dec 2026 22:00", REF, end_of_day=False)
        self.assertEqual((d.month, d.day, d.hour, d.minute), (12, 1, 22, 0))
        with self.assertRaises(ex.PhraseError):
            ex.parse_explicit_dt("not a date", REF)


class ExploreFunctionsTests(unittest.TestCase):
    def test_prune_only_managed_old_files(self):
        with tempfile.TemporaryDirectory() as td:
            old_dir = ex.EXPLORE_DIR
            ex.EXPLORE_DIR = td
            try:
                old = Path(td) / "battery-explore-old.html"
                new = Path(td) / "battery-explore-new.html"
                other = Path(td) / "keep-other.html"
                txt = Path(td) / "battery-explore-old.txt"
                for p in (old, new, other, txt):
                    p.write_text("x")
                now = time.time()
                os.utime(old, (now - 48 * 3600, now - 48 * 3600))
                os.utime(other, (now - 48 * 3600, now - 48 * 3600))
                os.utime(txt, (now - 48 * 3600, now - 48 * 3600))
                removed = ex.prune_explore(verbose=False)
                self.assertEqual(removed, ["battery-explore-old.html"])
                self.assertTrue(new.exists())
                self.assertTrue(other.exists())
                self.assertTrue(txt.exists())
                self.assertFalse(old.exists())
            finally:
                ex.EXPLORE_DIR = old_dir

    def test_noninteractive_generation_and_errors(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            shutil.copy2(SAMPLE, data / "samples.csv")
            cache = Path(td) / "cache"
            out = Path(td) / "out.html"
            rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache), "--phrase", "all", "--output", str(out), "--no-prune"])
            self.assertEqual(rc, 0)
            self.assertTrue(out.exists())
            html = out.read_text()
            self.assertIn("Temporary exploration", html)
            self.assertIn("1-minute samples", html)
            self.assertIn("delete this file when done", html)
            rows, _, _ = dashboard.load_data(str(out), None, None, "1m") if False else (None, None, None)
            import base64, gzip, json, re
            m = re.search(r'id="battery-data-b64">(.*?)</script>', html, re.S)
            data_rows = json.loads(gzip.decompress(base64.b64decode(m.group(1))))
            self.assertEqual(len(data_rows), 1440)
            # coarse resolution non-interactive
            out5 = Path(td) / "out5.html"
            rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache),
                          "--from", "2026-12-01 00:00", "--to", "2026-12-01 23:59", "--resolution", "5m",
                          "--output", str(out5), "--no-prune"])
            self.assertEqual(rc, 0)
            html5 = out5.read_text()
            m = re.search(r'id="battery-data-b64">(.*?)</script>', html5, re.S)
            rows5 = json.loads(gzip.decompress(base64.b64decode(m.group(1))))
            self.assertEqual(len(rows5), 288)
            self.assertIn("5-minute", html5)
            # bad phrase: exit code 2 and no traceback / no output file
            bad_out = Path(td) / "bad.html"
            import contextlib, io
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache), "--phrase", "nonsense gibberish", "--output", str(bad_out), "--no-prune"])
            self.assertEqual(rc, 2)
            self.assertFalse(bad_out.exists())
            self.assertIn("Couldn't understand", err.getvalue())
            # bad date: exit code 2 clean error
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache), "--from", "2026-02-30", "--to", "2026-03-01", "--output", str(bad_out), "--no-prune"])
            self.assertEqual(rc, 2)
            self.assertFalse(bad_out.exists())
            # no samples in range
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache), "--from", "2026-11-01", "--to", "2026-11-02", "--output", str(bad_out), "--no-prune"])
            self.assertEqual(rc, 1)
            self.assertIn("No samples", err.getvalue())

    def test_interactive_bad_inputs_do_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            shutil.copy2(SAMPLE, data / "samples.csv")
            cache = Path(td) / "cache"
            import io, contextlib
            inp = io.StringIO("nonsense\n?\n5\nlol\nq\n7\n")
            out = io.StringIO()
            old_stdin = os.sys.stdin
            try:
                os.sys.stdin = inp
                with contextlib.redirect_stdout(out):
                    rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache), "--no-prune"])
            finally:
                os.sys.stdin = old_stdin
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("Couldn't understand", text)
            self.assertIn("Examples:", text)
            self.assertIn("Bye.", text)


if __name__ == "__main__":
    unittest.main()
