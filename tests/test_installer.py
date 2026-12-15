import argparse
import contextlib
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from battery_thermal_log import installer, paths, schema
from battery_thermal_log.providers.base import BaseProvider, RawSample, probe_result
from battery_thermal_log.providers.linux import LinuxProvider

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample.csv"


class FakeProvider(BaseProvider):
    name = "fake"
    display_name = "Fake provider"

    def probe(self):
        return probe_result(self.name, self.display_name, "linux", RawSample(soc=80), ["Battery: FAKE0 (80%, discharging)"], ["GPU temperature"], ["fake note"])


def make_opts(**kw):
    base = dict(config=None, data_dir=None, cache_dir=None, install_dir=None, bin_dir=None, provider="auto", scheduler="none",
                no_gpu=False, no_fans=False, days=None, dry_run=True, yes=False, no_scheduler=False, no_verify=False,
                keep_config=False, purge_data=False)
    base.update(kw)
    return argparse.Namespace(**base)


def write_legacy_csv(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [",".join(schema.LEGACY_COLUMNS)]
    # two valid rows copied from sample but with legacy header
    for line in SAMPLE.read_text().splitlines()[1:4]:
        lines.append(line)
    path.write_text("\n".join(lines) + "\n")


class SchedulerPreviewTests(unittest.TestCase):
    def test_detect_scheduler(self):
        def fake_run(cmd, **kw):
            return SimpleNamespace(returncode=0, stdout="running\n", stderr="")

        sched, reason = installer.detect_scheduler("auto", platform="linux",
                                                   which=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
                                                   run=fake_run)
        self.assertEqual(sched, "systemd")
        sched, reason = installer.detect_scheduler("auto", platform="linux",
                                                   which=lambda n: "/usr/bin/crontab" if n == "crontab" else None,
                                                   run=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
        self.assertEqual(sched, "cron")
        sched, reason = installer.detect_scheduler("none", platform="linux", which=lambda n: None)
        self.assertEqual(sched, "none")

    def test_systemd_preview_units(self):
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            # fake existing unit to trigger pre-stop
            units_dir = installer._systemd_units_dir()
            # Don't touch the real user units dir: only test fresh preview here
            pv = installer.systemd_preview(bin_dir, platform="linux")
            names = sorted(Path(f["path"]).name for f in pv["files"])
            self.assertEqual(names, ["battery-graph.service", "battery-graph.timer", "battery-log.service", "battery-log.timer"])
            contents = {Path(f["path"]).name: f["content"] for f in pv["files"]}
            self.assertIn(str(bin_dir / "battery-log"), contents["battery-log.service"])
            self.assertIn("OnCalendar=*-*-* *:*:00", contents["battery-log.timer"])
            self.assertIn("OnCalendar=*-*-* *:*:05", contents["battery-graph.timer"])
            self.assertIn("Persistent=true", contents["battery-graph.timer"])
            self.assertIn(installer.MANAGED_MARKER, contents["battery-log.service"])
            post_cmds = [c["cmd"] for c in pv["post_commands"]]
            self.assertIn(["systemctl", "--user", "daemon-reload"], post_cmds)
            self.assertIn(["systemctl", "--user", "enable", "battery-log.timer", "battery-graph.timer"], post_cmds)
            # command previews contain quoted commands as strings with paths
            self.assertTrue(any("battery-log" in " ".join(x) for x in pv["commands_preview"]))

    def test_systemd_path_quoting(self):
        self.assertEqual(installer._systemd_quote("/tmp/a b/battery-log"), '"/tmp/a b/battery-log"')
        self.assertEqual(installer._systemd_quote("/tmp/100%/x"), "/tmp/100%%/x")

    def test_cron_block_merge_and_remove(self):
        block = installer._cron_block("/home/u/.local/bin", platform="linux")
        self.assertIn("# >>> battery-thermal-log >>>", block)
        self.assertIn("* * * * * /home/u/.local/bin/battery-log", block)
        self.assertIn("sleep 5; /home/u/.local/bin/battery-graph", block)
        merged = installer.merge_crontab("MAILTO=x\n0 1 * * * echo hi\n", block)
        self.assertIn("MAILTO=x", merged)
        self.assertEqual(merged.count("# >>> battery-thermal-log >>>"), 1)
        # replacing an existing block does not duplicate it
        merged2 = installer.merge_crontab(merged, block)
        self.assertEqual(merged2.count("# >>> battery-thermal-log >>>"), 1)
        self.assertIn("0 1 * * * echo hi", merged2)
        # preview reads existing crontab via injected runner
        def fake_run(cmd, **kw):
            return SimpleNamespace(returncode=0, stdout="0 1 * * * echo hi\n", stderr="")
        pv = installer.cron_preview("/home/u/.local/bin", platform="linux", which=lambda n: "/usr/bin/crontab", run=fake_run)
        self.assertTrue(pv["available"])
        self.assertFalse(pv["existing_block"])
        self.assertIn("crontab -", pv["commands_preview"][0])

    def test_launchd_preview_plist(self):
        pv = installer.launchd_preview("/home/u/.local/bin", platform="macos")
        self.assertEqual(len(pv["files"]), 2)
        for f in pv["files"]:
            data = plistlib.loads(f["content"].encode())
            self.assertEqual(data["StartInterval"], 60)
            self.assertTrue(data["RunAtLoad"])
            self.assertTrue(data["Label"].startswith("com.battery-thermal-log"))
            self.assertIn("/home/u/.local/bin/battery-", data["ProgramArguments"][0])
        self.assertEqual(len(pv["post_commands"]), 2)
        self.assertTrue(pv["post_commands"][0]["cmd"][:2] == ["launchctl", "bootstrap"])

    def test_schtasks_preview_commands(self):
        pv = installer.schtasks_preview(r"C:\Users\u\.local\bin", platform="windows")
        cmds = [c["cmd"] for c in pv["post_commands"]]
        self.assertEqual(len(cmds), 2)
        self.assertTrue(cmds[0][:6] == ["schtasks", "/Create", "/SC", "MINUTE", "/MO", "1"])
        self.assertIn(installer.TASK_LOGGER, cmds[0])
        self.assertIn("battery-log", cmds[0][-1])
        self.assertIn("/F", cmds[0])


class SetupApplyTests(unittest.TestCase):
    def make_env(self, td):
        root = Path(td)
        home = root / "home"
        dirs = dict(
            install_dir=root / "install",
            bin_dir=home / ".local" / "bin",
            config=root / "config" / "config.json",
            data_dir=root / "data",
            cache_dir=root / "cache",
        )
        return dirs

    def test_plan_apply_uninstall_no_scheduler(self):
        with tempfile.TemporaryDirectory() as td:
            dirs = self.make_env(td)
            write_legacy_csv(dirs["data_dir"] / "samples.csv")
            opts = make_opts(dry_run=False, yes=True, scheduler="none", **dirs)
            with mock.patch.object(installer, "create_provider", return_value=FakeProvider()):
                plan = installer.build_setup_plan(opts, platform="linux", which=lambda n: None, run=lambda *a, **k: None)
            kinds = [s["kind"] for s in plan["steps"]]
            self.assertIn("copy_app", kinds)
            self.assertEqual(kinds.count("write_wrapper"), 4)
            self.assertIn("write_config", kinds)
            self.assertIn("migrate_csv", kinds)
            self.assertNotIn("write_file", kinds)  # scheduler none
            self.assertIn("run", kinds)  # verification steps
            # backup root shouldn't exist before apply
            self.assertFalse((dirs["install_dir"] / "backups").exists())
            # print plan should work
            buf = io.StringIO()
            installer.print_setup_plan(plan, out=buf)
            self.assertIn("Planned changes:", buf.getvalue())
            # apply (no external commands needed; scheduler none; run steps invoke wrappers, should work)
            res = installer.apply_setup_plan(plan)
            self.assertTrue(res["ok"], res)
            self.assertTrue((dirs["install_dir"] / "app" / "battery_thermal_log" / "logger.py").exists())
            self.assertTrue((dirs["install_dir"] / "app" / "battery_thermal_log" / "templates" / "dashboard.html").exists())
            for name in installer.WRAPPER_MODULES:
                w = dirs["bin_dir"] / name
                self.assertTrue(w.exists(), name)
                self.assertIn(installer.WRAPPER_MARKER, w.read_text())
                self.assertTrue(os.access(w, os.X_OK))
            cfg = json.loads(dirs["config"].read_text())
            self.assertEqual(cfg["data_dir"], str(dirs["data_dir"]))
            self.assertEqual(cfg["dashboard_days"], 60)
            self.assertEqual(cfg["include_fans"], True)
            self.assertEqual(cfg["include_gpu"], True)
            self.assertEqual(schema.inspect_header(str(dirs["data_dir"] / "samples.csv")), "canonical")
            self.assertEqual(len(list(dirs["data_dir"].glob("samples.csv.pre-v2-*.bak"))), 1)
            # installed wrapper should work (help exits 0) even though config path is custom
            r = subprocess.run([str(dirs["bin_dir"] / "battery-graph"), "--help"], capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stderr)
            # data dir still has original rows + maybe verification sample row; at least 4 lines incl header
            self.assertGreaterEqual(len((dirs["data_dir"] / "samples.csv").read_text().splitlines()), 4)

            # uninstall
            uopts = make_opts(dry_run=False, yes=True, scheduler="none", **dirs)
            uplan = installer.build_uninstall_plan(uopts, platform="linux", which=lambda n: None, run=lambda *a, **k: None)
            self.assertIn("remove_tree", [s["kind"] for s in uplan["steps"]])
            ures = installer.apply_uninstall_plan(uplan)
            self.assertTrue(ures["ok"], ures)
            for name in installer.WRAPPER_MODULES:
                self.assertFalse((dirs["bin_dir"] / name).exists())
            self.assertFalse((dirs["install_dir"] / "app").exists())
            self.assertFalse(dirs["config"].exists())
            self.assertTrue((dirs["data_dir"] / "samples.csv").exists())  # data preserved by default

    def test_plan_systemd_with_fake_runner_and_missing_csv(self):
        with tempfile.TemporaryDirectory() as td:
            dirs = self.make_env(td)
            def fake_run(cmd, **kw):
                return SimpleNamespace(returncode=0, stdout="running\n", stderr="")
            opts = make_opts(dry_run=True, scheduler="auto", **dirs)
            with mock.patch.object(installer, "create_provider", return_value=FakeProvider()):
                plan = installer.build_setup_plan(opts, platform="linux",
                                                  which=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
                                                  run=fake_run)
            self.assertEqual(plan["scheduler"], "systemd")
            kinds = [s["kind"] for s in plan["steps"]]
            self.assertIn("ensure_csv", kinds)
            self.assertEqual(kinds.count("write_file"), 4)
            self.assertIn("run_cmds", kinds)
            # dry-run plan should not have created any files/dirs
            self.assertFalse(dirs["install_dir"].exists())
            self.assertFalse(dirs["config"].exists())
            self.assertFalse(dirs["data_dir"].exists())

    def test_unmanaged_wrapper_skipped_on_uninstall(self):
        with tempfile.TemporaryDirectory() as td:
            dirs = self.make_env(td)
            dirs["bin_dir"].mkdir(parents=True)
            custom = dirs["bin_dir"] / "battery-log"
            custom.write_text("#!/bin/sh\necho mine\n")
            (dirs["install_dir"] / "app").mkdir(parents=True)
            uopts = make_opts(dry_run=True, scheduler="none", **dirs)
            plan = installer.build_uninstall_plan(uopts, platform="linux", which=lambda n: None, run=lambda *a, **k: None)
            kinds_by_path = {(s["kind"], s.get("path")): s for s in plan["steps"]}
            self.assertIn(("skip", str(custom)), kinds_by_path)
            installer.apply_uninstall_plan(plan)
            self.assertTrue(custom.exists())
            self.assertEqual(custom.read_text(), "#!/bin/sh\necho mine\n")

    def test_uninstall_auto_detects_cron_when_systemd_also_available(self):
        with tempfile.TemporaryDirectory() as td:
            dirs = self.make_env(td)
            dirs["bin_dir"].mkdir(parents=True)
            (dirs["install_dir"] / "app").mkdir(parents=True)
            block = installer._cron_block(dirs["bin_dir"], platform="linux")

            def fake_run(cmd, **kw):
                if cmd[:2] == ["crontab", "-l"]:
                    return SimpleNamespace(returncode=0, stdout="0 1 * * * echo hi\n" + block, stderr="")
                return SimpleNamespace(returncode=0, stdout="running\n", stderr="")

            def fake_which(name):
                return {"systemctl": "/usr/bin/systemctl", "crontab": "/usr/bin/crontab"}.get(name)

            uopts = make_opts(dry_run=True, scheduler="auto", **dirs)
            with mock.patch.object(installer, "_systemd_units_dir", return_value=Path(td) / "empty-systemd"):
                plan = installer.build_uninstall_plan(uopts, platform="linux", which=fake_which, run=fake_run)
            self.assertEqual(plan["scheduler"], "cron")
            kinds = [s["kind"] for s in plan["steps"]]
            self.assertIn("cron_remove", kinds)
            self.assertFalse(any("systemd" in s.get("title", "").lower() for s in plan["steps"]))

    def test_uninstall_auto_detects_systemd_units(self):
        with tempfile.TemporaryDirectory() as td:
            dirs = self.make_env(td)
            dirs["bin_dir"].mkdir(parents=True)
            (dirs["install_dir"] / "app").mkdir(parents=True)
            units = Path(td) / "systemd"
            units.mkdir()
            (units / "battery-log.timer").write_text("[Timer]\n")
            uopts = make_opts(dry_run=True, scheduler="auto", **dirs)
            fake_which = lambda n: "/usr/bin/systemctl" if n == "systemctl" else None
            def fake_run(cmd, **kw):
                return SimpleNamespace(returncode=0, stdout="running\n", stderr="")
            with mock.patch.object(installer, "_systemd_units_dir", return_value=units):
                plan = installer.build_uninstall_plan(uopts, platform="linux", which=fake_which, run=fake_run)
            self.assertEqual(plan["scheduler"], "systemd")
            self.assertTrue(any(s["kind"] == "remove_file" and str(units / "battery-log.timer") == s.get("path") for s in plan["steps"]))

    def test_rerun_setup_preserves_config_values(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dirs = self.make_env(td)
            cfg_path = Path(dirs["config"])
            cfg_path.parent.mkdir(parents=True)
            custom_data = root / "custom-data"
            custom_cache = root / "custom-cache"
            cfg_path.write_text(json.dumps({
                "data_dir": str(custom_data),
                "cache_dir": str(custom_cache),
                "dashboard_days": 14,
                "include_gpu": False,
                "include_fans": False,
                "query_nvidia_smi": False,
            }))
            opts_kwargs = dict(dirs)
            opts_kwargs["data_dir"] = None  # simulate rerun without --data-dir
            opts_kwargs["cache_dir"] = None
            opts = make_opts(dry_run=True, scheduler="none", **opts_kwargs)
            with mock.patch.object(installer, "create_provider", return_value=FakeProvider()):
                plan = installer.build_setup_plan(opts, platform="linux", which=lambda n: None, run=lambda *a, **k: None)
            self.assertEqual(plan["dirs"]["data_dir"], custom_data)
            self.assertEqual(plan["dirs"]["cache_dir"], custom_cache)
            self.assertFalse(plan["options"]["include_gpu"])
            self.assertFalse(plan["options"]["include_fans"])
            write_cfg = [s for s in plan["steps"] if s["kind"] == "write_config"][0]
            new_cfg = json.loads(write_cfg["content"])
            self.assertEqual(new_cfg["data_dir"], str(custom_data))
            self.assertEqual(new_cfg["cache_dir"], str(custom_cache))
            self.assertEqual(new_cfg["dashboard_days"], 14)
            self.assertFalse(new_cfg["include_gpu"])
            self.assertFalse(new_cfg["include_fans"])
            self.assertFalse(new_cfg["query_nvidia_smi"])

    def test_unknown_csv_header_blocks_apply(self):
        with tempfile.TemporaryDirectory() as td:
            dirs = self.make_env(td)
            dirs["data_dir"].mkdir(parents=True)
            (dirs["data_dir"] / "samples.csv").write_text("bad,header\n1,2\n")
            opts = make_opts(dry_run=False, yes=True, scheduler="none", no_verify=True, **dirs)
            with mock.patch.object(installer, "create_provider", return_value=FakeProvider()):
                plan = installer.build_setup_plan(opts, platform="linux", which=lambda n: None, run=lambda *a, **k: None)
            self.assertTrue(any(s["kind"] == "error" for s in plan["steps"]))
            with self.assertRaises(installer.InstallerError):
                installer.apply_setup_plan(plan)
            self.assertEqual((dirs["data_dir"] / "samples.csv").read_text(), "bad,header\n1,2\n")
            # No earlier plan steps may run when the plan has a blocking error.
            self.assertFalse(dirs["install_dir"].exists())
            self.assertFalse(dirs["config"].exists())
            self.assertFalse(dirs["bin_dir"].exists())


if __name__ == "__main__":
    unittest.main()
