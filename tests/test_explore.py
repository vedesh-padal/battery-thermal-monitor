import contextlib
import csv
import datetime as dt
import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from battery_thermal_log import dashboard, explore as ex

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample.csv"
REF = dt.datetime(2026, 12, 15, 23, 50).astimezone()
with open(SAMPLE, newline="", encoding="utf-8") as _sample_file:
    _sample_rows = list(csv.DictReader(_sample_file))
SAMPLE_START_EPOCH = int(_sample_rows[0]["epoch"])
SAMPLE_END_EPOCH = int(_sample_rows[-1]["epoch"])
del _sample_rows


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def local_stamp(epoch):
    return dt.datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M")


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
        self.check("Dec 30 to Jan 2 2027", "2026-12-30 00:00:00", "2027-01-02 23:59:59")
        self.check("30 Dec to 2 Jan 2027", "2026-12-30 00:00:00", "2027-01-02 23:59:59")
        self.check("Jan 2 to Dec 30 2027", "2027-01-02 00:00:00", "2027-12-30 23:59:59")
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


class OpenInBrowserTests(unittest.TestCase):
    def test_opener_exit_zero_with_stderr_warning_is_success(self):
        calls = []
        stdout = io.StringIO()

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stderr='F: Not sharing "/usr/lib" with sandbox\n[2] Sandbox: EPERM\n')

        def fake_which(name):
            return {"xdg-open": "/usr/bin/xdg-open", "gio": "/usr/bin/gio", "google-chrome": "/usr/bin/google-chrome"}.get(name)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(ex.sys, "platform", "linux"), \
                mock.patch.object(ex.shutil, "which", side_effect=fake_which), \
                mock.patch.object(ex.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(ex.subprocess, "Popen") as popen, \
                contextlib.redirect_stdout(stdout):
            ok = ex.open_in_browser(Path(td) / "test.html")
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(Path(calls[0][0]).name, "xdg-open")
        popen.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")

    def test_falls_back_to_gio_only_when_opener_fails(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if Path(cmd[0]).name == "xdg-open":
                return SimpleNamespace(returncode=1, stderr="No application is registered\n")
            return SimpleNamespace(returncode=0, stderr="harmless warning\n")

        def fake_which(name):
            return {"xdg-open": "/usr/bin/xdg-open", "gio": "/usr/bin/gio", "google-chrome": "/usr/bin/google-chrome"}.get(name)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(ex.sys, "platform", "linux"), \
                mock.patch.object(ex.shutil, "which", side_effect=fake_which), \
                mock.patch.object(ex.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(ex.subprocess, "Popen") as popen:
            ok = ex.open_in_browser(Path(td) / "test.html")
        self.assertTrue(ok)
        self.assertEqual([Path(c[0]).name for c in calls], ["xdg-open", "gio"])
        popen.assert_not_called()

    def test_direct_browser_fallback_detaches_and_does_not_kill(self):
        fake_proc = mock.Mock()
        fake_proc.wait.side_effect = subprocess.TimeoutExpired(["browser"], 0.8)
        fake_proc.kill = mock.Mock()

        def fake_which(name):
            return "/usr/bin/google-chrome" if name == "google-chrome" else None

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(ex.sys, "platform", "linux"), \
                mock.patch.object(ex.shutil, "which", side_effect=fake_which), \
                mock.patch.object(ex.subprocess, "Popen", return_value=fake_proc) as popen:
            t0 = time.time()
            ok = ex.open_in_browser(Path(td) / "test.html")
            elapsed = time.time() - t0
        self.assertTrue(ok)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertIn("--new-window", args[0])
        self.assertTrue(kwargs.get("start_new_session"))
        fake_proc.wait.assert_called_once()
        fake_proc.kill.assert_not_called()
        self.assertLess(elapsed, 0.7)

    def test_all_failures_print_friendly_message(self):
        def fake_run(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stderr="opener error line\n")

        def fake_which(name):
            return "/usr/bin/xdg-open" if name == "xdg-open" else None

        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(ex.sys, "platform", "linux"), \
                mock.patch.object(ex.shutil, "which", side_effect=fake_which), \
                mock.patch.object(ex.subprocess, "run", side_effect=fake_run), \
                contextlib.redirect_stdout(stdout):
            ok = ex.open_in_browser(Path(td) / "test.html")
        self.assertFalse(ok)
        text = stdout.getvalue()
        self.assertIn("Could not open a browser automatically.", text)
        self.assertIn("xdg-open: opener error line", text)
        self.assertIn("Open this file manually:", text)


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
            # coarse resolution non-interactive (use local times of the sample bounds)
            out5 = Path(td) / "out5.html"
            rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache),
                          "--from", local_stamp(SAMPLE_START_EPOCH), "--to", local_stamp(SAMPLE_END_EPOCH),
                          "--resolution", "5m", "--output", str(out5), "--no-prune"])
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

    def test_help_mentions_current_cache_path(self):
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                ex.main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("~/.cache/battery-thermal-log/explore/", out.getvalue())
        self.assertNotIn("~/.cache/battery-log/explore/", out.getvalue())

    def test_reversed_explicit_dates_preserve_full_day_semantics(self):
        ref = dt.datetime(2026, 12, 16, 1, 0).astimezone()
        start_dt = ex.parse_explicit_dt("2026-12-05", ref, False)
        end_dt = ex.parse_explicit_dt("2026-12-01", ref, True)
        start_after, end_after = ex.swap_explicit_datetimes(start_dt, end_dt, "2026-12-05", "2026-12-01")
        self.assertEqual((start_after.month, start_after.day, start_after.hour, start_after.minute, start_after.second),
                         (12, 1, 0, 0, 0))
        self.assertEqual((end_after.month, end_after.day, end_after.hour, end_after.minute, end_after.second),
                         (12, 5, 23, 59, 59))
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            shutil.copy2(SAMPLE, data / "samples.csv")
            cache = Path(td) / "cache"
            out = Path(td) / "reversed.html"
            # Date-only reversed inputs: after swap, the full-day bounds must
            # cover the entire 24h sample regardless of the runner timezone.
            min_date = dt.datetime.fromtimestamp(SAMPLE_START_EPOCH).astimezone()
            max_date = dt.datetime.fromtimestamp(SAMPLE_END_EPOCH).astimezone()
            reversed_from = (max_date + dt.timedelta(days=1)).strftime("%Y-%m-%d")
            reversed_to = min_date.strftime("%Y-%m-%d")
            rc = ex.main(["--csv", str(data / "samples.csv"), "--cache-dir", str(cache),
                          "--from", reversed_from, "--to", reversed_to, "--resolution", "1m",
                          "--output", str(out), "--no-prune"])
            self.assertEqual(rc, 0)
            self.assertTrue(out.exists())
            html = out.read_text()
            import base64, gzip, json, re
            m = re.search(r'id="battery-data-b64">(.*?)</script>', html, re.S)
            rows = json.loads(gzip.decompress(base64.b64decode(m.group(1))))
            self.assertEqual(len(rows), 1440)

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
