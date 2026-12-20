import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from battery_thermal_log.providers.linux import LinuxProvider
from battery_thermal_log.providers.macos import MacOSProvider, parse_ioreg, parse_pmset, parse_temp_output
from battery_thermal_log.providers.windows import WindowsProvider, parse_battery_json, parse_lhm_json


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(text))


def add_temp(hw, idx, label, value):
    (hw / ("temp%d_input" % idx)).write_text(str(value))
    if label:
        (hw / ("temp%d_label" % idx)).write_text(label)


def add_fan(hw, idx, value):
    (hw / ("fan%d_input" % idx)).write_text(str(value))


class LinuxProviderTests(unittest.TestCase):
    def build_fake_sysfs(self, td, gpu_status="active"):
        root = Path(td) / "sys"
        # power supplies
        bat = root / "class" / "power_supply" / "BAT0"
        write(bat / "type", "Battery")
        write(bat / "capacity", "80")
        write(bat / "voltage_now", "12000000")
        write(bat / "energy_now", "40000000")
        write(bat / "energy_full", "50000000")
        write(bat / "status", "Charging")
        ac = root / "class" / "power_supply" / "ACAD"
        write(ac / "type", "Mains")
        write(ac / "online", "1")
        # hwmon entries
        hwbase = root / "class" / "hwmon"
        # coretemp
        h0 = hwbase / "hwmon0"
        write(h0 / "name", "coretemp")
        add_temp(h0, 1, "Package id 0", 45000)
        add_temp(h0, 2, "Core 0", 43000)
        # nvme 3c
        h1 = hwbase / "hwmon1"
        write(h1 / "name", "nvme")
        add_temp(h1, 1, "Composite", 36000)
        dev1 = root / "devices" / "pci0000:00" / "0000:00:1b.6" / "0000:3c:00.0" / "nvme" / "nvme1"
        dev1.mkdir(parents=True)
        os.symlink(dev1, h1 / "device")
        # hp fans
        h2 = hwbase / "hwmon2"
        write(h2 / "name", "hp")
        add_fan(h2, 1, 2300)
        add_fan(h2, 2, 2100)
        # nvme 3d and 3b out of order to check sorting
        h3 = hwbase / "hwmon3"
        write(h3 / "name", "nvme")
        add_temp(h3, 1, "Composite", 41000)
        dev3 = root / "devices" / "pci0000:00" / "0000:00:1d.0" / "0000:3d:00.0" / "nvme" / "nvme2"
        dev3.mkdir(parents=True)
        os.symlink(dev3, h3 / "device")
        h4 = hwbase / "hwmon4"
        write(h4 / "name", "nvme")
        add_temp(h4, 1, "Composite", 52000)
        dev4 = root / "devices" / "pci0000:00" / "0000:00:1b.4" / "0000:3b:00.0" / "nvme" / "nvme0"
        dev4.mkdir(parents=True)
        os.symlink(dev4, h4 / "device")
        # pch / wifi
        h5 = hwbase / "hwmon5"
        write(h5 / "name", "pch_cometlake")
        add_temp(h5, 1, "", 47000)
        h6 = hwbase / "hwmon6"
        write(h6 / "name", "iwlwifi_1")
        add_temp(h6, 1, "", 49000)
        # nvidia pci device
        nv = root / "bus" / "pci" / "devices" / "0000:01:00.0"
        write(nv / "vendor", "0x10de")
        write(nv / "class", "0x030000")
        write(nv / "power" / "runtime_status", gpu_status)
        proc = Path(td) / "proc"
        write(proc / "sys" / "kernel" / "random" / "boot_id", "boot-1\n")
        return root, proc

    def test_auto_discovery_and_read(self):
        with tempfile.TemporaryDirectory() as td:
            root, proc = self.build_fake_sysfs(td)
            calls = []

            def fake_run(cmd, **kw):
                calls.append(cmd)
                if any(str(x).startswith("--query-gpu") for x in cmd):
                    return SimpleNamespace(returncode=0, stdout="55\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            p = LinuxProvider({"include_gpu": True, "include_fans": True, "query_nvidia_smi": True},
                              sysfs_root=root, proc_root=proc, which=lambda n: "/usr/bin/nvidia-smi" if n == "nvidia-smi" else None,
                              run=fake_run)
            self.assertEqual(p.battery_dir.name, "BAT0")
            self.assertEqual(p.ac_dir.name, "ACAD")
            s = p.read()
            self.assertEqual(s.soc, 80.0)
            self.assertAlmostEqual(s.volts, 12.0, places=3)
            self.assertAlmostEqual(s.energy_wh, 40.0, places=3)
            self.assertAlmostEqual(s.full_wh, 50.0, places=3)
            self.assertEqual(s.state, "charging")
            self.assertEqual(s.ac, 1)
            self.assertEqual(s.temps["cpu_c"], 45.0)
            self.assertEqual(s.temps["gpu_c"], 55.0)
            self.assertEqual(s.temps["pch_c"], 47.0)
            self.assertEqual(s.temps["wifi_c"], 49.0)
            # sorted by PCI slot 3b, 3c, 3d
            self.assertEqual(s.temps["nvme_1_c"], 52.0)
            self.assertEqual(s.temps["nvme_2_c"], 36.0)
            self.assertEqual(s.temps["nvme_3_c"], 41.0)
            self.assertEqual(s.fans["fan1_rpm"], 2300)
            self.assertEqual(s.fans["fan2_rpm"], 2100)
            self.assertEqual(p.boot_id(), "boot-1")
            probe = p.probe()
            joined = "\n".join(probe["found"])
            self.assertIn("Battery: BAT0", joined)
            self.assertIn("NVMe 1", joined)
            self.assertIn("GPU temperature: nvidia-smi", joined)
            self.assertIn("Fan 1", joined)

    def test_suspended_nvidia_gpu_is_not_woken(self):
        with tempfile.TemporaryDirectory() as td:
            root, proc = self.build_fake_sysfs(td, gpu_status="suspended")
            called = []

            def fake_run(cmd, **kw):
                called.append(cmd)
                return SimpleNamespace(returncode=0, stdout="55\n", stderr="")

            p = LinuxProvider({"include_gpu": True, "query_nvidia_smi": True}, sysfs_root=root, proc_root=proc,
                              which=lambda n: "/usr/bin/nvidia-smi", run=fake_run)
            s = p.read()
            self.assertIsNone(s.temps["gpu_c"])
            self.assertEqual(called, [])

    def test_charge_now_fallback_and_no_hardware(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sys"
            bat = root / "class" / "power_supply" / "BAT1"
            write(bat / "type", "Battery")
            write(bat / "charge_now", "2500000")   # 2.5 Ah
            write(bat / "charge_full", "5000000")  # 5.0 Ah
            write(bat / "voltage_now", "12000000")  # 12 V
            write(bat / "status", "Discharging")
            p = LinuxProvider({"include_gpu": False}, sysfs_root=root, proc_root=Path(td) / "proc", which=lambda n: None)
            s = p.read()
            self.assertEqual(s.soc, 50.0)
            self.assertAlmostEqual(s.volts, 12.0, places=3)
            self.assertAlmostEqual(s.energy_wh, 30.0, places=3)
            self.assertAlmostEqual(s.full_wh, 60.0, places=3)
            self.assertEqual(s.state, "discharging")
            self.assertEqual(s.ac, 0)
        with tempfile.TemporaryDirectory() as td:
            p = LinuxProvider({}, sysfs_root=Path(td) / "empty", proc_root=Path(td) / "proc", which=lambda n: None)
            s = p.read()
            self.assertFalse(s.has_any_data())
            probe = p.probe()
            self.assertTrue(any("battery" in m.lower() for m in probe["missing"]))


class MacOSParseTests(unittest.TestCase):
    def test_pmset_parsing(self):
        out = parse_pmset("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t85%; discharging; 3:42 remaining present: true\n")
        self.assertEqual(out, {"soc": 85.0, "state": "discharging", "ac": 0})
        out = parse_pmset("Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t62%; charging; 0:42 remaining present: true\n")
        self.assertEqual(out, {"soc": 62.0, "state": "charging", "ac": 1})
        out = parse_pmset("Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t100%; charged; 0:00 remaining present: true\n")
        self.assertEqual(out["state"], "full")
        self.assertEqual(out["ac"], 1)
        out = parse_pmset("Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t76%; AC attached; not charging present: true\n")
        self.assertEqual(out, {"soc": 76.0, "state": "not charging", "ac": 1})
        self.assertEqual(parse_pmset("")["soc"], None)

    def test_ioreg_and_temp_parsing(self):
        io = '"Voltage" = 12200\n"AppleRawCurrentCapacity" = 3000\n"AppleRawMaxCapacity" = 5000\n'
        out = parse_ioreg(io)
        self.assertAlmostEqual(out["volts"], 12.2, places=2)
        self.assertAlmostEqual(out["full_wh"], 61.0, places=2)
        self.assertAlmostEqual(out["energy_wh"], 36.6, places=2)
        self.assertIsNone(parse_ioreg("garbage")["full_wh"])
        self.assertEqual(parse_temp_output("54.5°C\n"), 54.5)
        self.assertIsNone(parse_temp_output("n/a"))
        self.assertIsNone(parse_temp_output("999"))
        self.assertIsNone(parse_temp_output("0.0°C\n"))
        self.assertIsNone(parse_temp_output("-5.0°C\n"))

    def test_apple_silicon_zero_cpu_temp_is_ignored(self):
        def fake_run(cmd, **kw):
            name = os.path.basename(cmd[0])
            if name == "pmset":
                return SimpleNamespace(returncode=0, stdout="Now drawing from 'AC Power'\n -InternalBattery-0\t76%; AC attached; not charging present: true\n", stderr="")
            if name == "ioreg":
                return SimpleNamespace(returncode=0, stdout='"Voltage" = 12000\n', stderr="")
            if name == "osx-cpu-temp":
                return SimpleNamespace(returncode=0, stdout="0.0°C\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        p = MacOSProvider({"include_gpu": False}, which=lambda n: "/usr/bin/osx-cpu-temp" if n == "osx-cpu-temp" else None, run=fake_run)
        s = p.read()
        self.assertEqual(s.state, "not charging")
        self.assertEqual(s.ac, 1)
        self.assertIsNone(s.temps["cpu_c"])
        probe = p.probe()
        self.assertFalse(any("CPU temperature" in f for f in probe["found"]))
        self.assertTrue(any("osx-cpu-temp" in m for m in probe["missing"]))

    def test_provider_uses_injected_runner(self):
        def fake_run(cmd, **kw):
            name = os.path.basename(cmd[0])
            if name == "pmset":
                return SimpleNamespace(returncode=0, stdout="Now drawing from 'Battery Power'\n -InternalBattery-0\t70%; discharging; 2:00 remaining present: true\n", stderr="")
            if name == "ioreg":
                return SimpleNamespace(returncode=0, stdout='"Voltage" = 12000\n', stderr="")
            if name == "osx-cpu-temp":
                return SimpleNamespace(returncode=0, stdout="51.0°C\n", stderr="")
            if name == "nvidia-smi":
                return SimpleNamespace(returncode=0, stdout="46\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        p = MacOSProvider({"include_gpu": True}, which=lambda n: "/usr/bin/" + n if n in ("osx-cpu-temp", "nvidia-smi") else None, run=fake_run)
        s = p.read()
        self.assertEqual(s.soc, 70.0)
        self.assertEqual(s.state, "discharging")
        self.assertEqual(s.ac, 0)
        self.assertEqual(s.temps["cpu_c"], 51.0)
        self.assertEqual(s.temps["gpu_c"], 46.0)
        self.assertAlmostEqual(s.volts, 12.0)


class WindowsParseTests(unittest.TestCase):
    def test_battery_json(self):
        out = parse_battery_json('{"soc": 75, "status": 6, "name": "Battery", "powerOnline": 1, "full": 60000, "designed": 65000, "voltage": 12000}')
        self.assertEqual(out["soc"], 75.0)
        self.assertEqual(out["state"], "charging")
        self.assertEqual(out["ac"], 1)
        self.assertAlmostEqual(out["full_wh"], 60.0)
        self.assertAlmostEqual(out["energy_wh"], 45.0)
        self.assertAlmostEqual(out["volts"], 12.0)
        out = parse_battery_json('{"soc": 40, "status": 1, "powerOnline": 0}')
        self.assertEqual(out["state"], "discharging")
        self.assertEqual(out["ac"], 0)
        self.assertIsNone(out["full_wh"])
        self.assertEqual(parse_battery_json("not json")["soc"], None)

    def test_lhm_json(self):
        data = (
            '[{"Name":"CPU Package","SensorType":"Temperature","Value":55.5},'
            '{"Name":"GPU Core","SensorType":"Temperature","Value":48.0},'
            '{"Name":"NVMe 1","SensorType":"Temperature","Value":42.0},'
            '{"Name":"Fan #1","SensorType":"Fan","Value":2400},'
            '{"Name":"CPU Load","SensorType":"Load","Value":35}]'
        )
        out = parse_lhm_json(data)
        self.assertEqual(out["temps"]["cpu_c"], 55.5)
        self.assertEqual(out["temps"]["gpu_c"], 48.0)
        self.assertEqual(out["temps"]["nvme_1_c"], 42.0)
        self.assertEqual(out["fans"]["fan1_rpm"], 2400)
        self.assertIsNone(out["temps"]["wifi_c"])
        self.assertEqual(parse_lhm_json("")["found"], [])

    def test_provider_with_injected_ps(self):
        calls = []

        def fake_run(cmd, **kw):
            script = cmd[-1]
            calls.append(script)
            if "Win32_Battery" in script:
                return SimpleNamespace(returncode=0, stdout='{"soc": 55, "status": 3, "powerOnline": 1, "full": 64000, "name": "BAT"}', stderr="")
            if "LibreHardwareMonitor" in script:
                return SimpleNamespace(returncode=0, stdout='[{"Name":"CPU Package","SensorType":"Temperature","Value":52.0}]', stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        p = WindowsProvider({"include_gpu": True}, which=lambda n: "powershell" if n == "powershell" else None, run=fake_run)
        s = p.read()
        self.assertEqual(s.soc, 55.0)
        self.assertEqual(s.state, "full")
        self.assertEqual(s.ac, 1)
        self.assertEqual(s.temps["cpu_c"], 52.0)
        self.assertAlmostEqual(s.full_wh, 64.0)


if __name__ == "__main__":
    unittest.main()
