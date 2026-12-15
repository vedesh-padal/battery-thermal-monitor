"""Windows provider.

Battery/AC state comes from PowerShell CIM/WMI queries (Win32_Battery and
root/wmi battery classes). Temperatures and fan speeds are optional and read
from LibreHardwareMonitor's WMI namespace when LibreHardwareMonitor is running
with WMI enabled; NVIDIA GPU temperature falls back to nvidia-smi.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

from .base import BaseProvider, RawSample, probe_result
from ..schema import FAN_KEYS, TEMP_KEYS

BATTERY_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$out = @{}
$b = Get-CimInstance Win32_Battery | Select-Object -First 1
if ($b) {
  $out.soc = $b.EstimatedChargeRemaining
  $out.status = $b.BatteryStatus
  $out.name = $b.Name
}
$bs = Get-CimInstance -Namespace root/wmi -ClassName BatteryStatus | Select-Object -First 1
if ($bs) { $out.powerOnline = $bs.PowerOnline }
$full = Get-CimInstance -Namespace root/wmi -ClassName BatteryFullChargedCapacity | Select-Object -First 1
if ($full) { $out.full = $full.FullChargedCapacity }
$static = Get-CimInstance -Namespace root/wmi -ClassName BatteryStaticData | Select-Object -First 1
if ($static) { $out.designed = $static.DesignedCapacity; $out.voltage = $static.DesignedVoltage }
$out | ConvertTo-Json -Compress
"""

LHM_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$s = Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor | Where-Object { $_.SensorType -eq 'Temperature' -or $_.SensorType -eq 'Fan' } | Select-Object Name, SensorType, Value
if ($s) { $s | ConvertTo-Json -Compress }
"""


def _to_wh(value):
    """FullChargedCapacity is normally mWh; be forgiving of already-Wh values."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return v / 1000.0 if v > 1000 else v


def parse_battery_json(text):
    out = {"soc": None, "state": "", "ac": None, "volts": None, "energy_wh": None, "full_wh": None,
           "name": "", "notes": []}
    if not text or not text.strip():
        return out
    try:
        data = json.loads(text.lstrip("\ufeff").strip())
    except ValueError:
        return out
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return out
    name = data.get("name") or ""
    out["name"] = str(name)
    soc = data.get("soc")
    try:
        if soc is not None:
            out["soc"] = float(soc)
    except (TypeError, ValueError):
        pass
    status_raw = data.get("status")
    try:
        status = int(status_raw) if status_raw is not None else None
    except (TypeError, ValueError):
        status = None
    status_map = {
        1: "discharging", 2: "not charging", 3: "full",
        4: "discharging", 5: "discharging",
        6: "charging", 7: "charging", 8: "charging", 9: "charging",
        11: "not charging",
    }
    if status in status_map:
        out["state"] = status_map[status]
    power_online = data.get("powerOnline")
    if power_online is not None:
        try:
            out["ac"] = 1 if bool(int(power_online)) else 0
        except (TypeError, ValueError):
            pass
    if out["ac"] is None and status is not None:
        out["ac"] = 1 if status in (2, 3, 6, 7, 8, 9, 11) else (0 if status in (1, 4, 5) else None)
    if not out["state"] and out["ac"] is not None:
        if out["ac"]:
            out["state"] = "full" if out["soc"] is not None and out["soc"] >= 100 else "charging"
        else:
            out["state"] = "discharging"
    voltage = data.get("voltage")
    try:
        if voltage is not None:
            v = float(voltage)
            out["volts"] = v / 1000.0 if v > 100 else v
    except (TypeError, ValueError):
        pass
    full_wh = _to_wh(data.get("full"))
    out["full_wh"] = full_wh
    if full_wh is not None and out["soc"] is not None:
        out["energy_wh"] = full_wh * out["soc"] / 100.0
    return out


def parse_lhm_json(text):
    """Parse LibreHardwareMonitor WMI Sensor rows into canonical temps/fans."""
    out = {"temps": {k: None for k in TEMP_KEYS}, "fans": {k: None for k in FAN_KEYS}, "found": []}
    if not text or not text.strip():
        return out
    try:
        data = json.loads(text.lstrip("\ufeff").strip())
    except ValueError:
        return out
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return out
    temps, fans = [], []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        stype = item.get("SensorType", item.get("sensorType"))
        stype = str(stype).strip().lower() if stype is not None else ""
        try:
            value = float(item.get("Value", item.get("value")))
        except (TypeError, ValueError):
            continue
        if "temp" in stype and -40.0 <= value <= 200.0:
            temps.append((name, value))
        elif "fan" in stype and 0.0 <= value <= 30000.0:
            fans.append((name, value))
    if not temps and not fans:
        return out

    def pick_temp(patterns, exclude=()):
        for pat in patterns:
            rx = re.compile(pat, re.I)
            for name, val in temps:
                if rx.search(name) and not any(re.search(ex, name, re.I) for ex in exclude):
                    return name, val
        return None

    cpu = pick_temp([r"CPU Package", r"CPU \(Tctl/Tdie\)", r"Core \(Tctl/Tdie\)", r"CPU", r"Package"], exclude=(r"GPU",))
    if cpu:
        out["temps"]["cpu_c"] = round(cpu[1], 1)
        out["found"].append("CPU temperature: LHM %s" % cpu[0])
    gpu = pick_temp([r"GPU Core", r"^GPU$", r"GPU"], exclude=(r"Hot ?Spot", r"Memory", r"VRM"))
    if gpu:
        out["temps"]["gpu_c"] = round(gpu[1], 1)
        out["found"].append("GPU temperature: LHM %s" % gpu[0])
    nvme_seen = []
    for name, val in sorted(temps, key=lambda x: x[0]):
        if re.search(r"NVMe|SSD|Drive|Hard|Storage", name, re.I):
            if name not in nvme_seen:
                nvme_seen.append(name)
    for idx, name in enumerate(nvme_seen[:3], start=1):
        val = dict(temps).get(name)
        if val is not None:
            out["temps"]["nvme_%d_c" % idx] = round(val, 1)
            out["found"].append("NVMe/Drive temperature: LHM %s" % name)
    for idx, (name, val) in enumerate(sorted(fans, key=lambda x: x[0])[:2], start=1):
        out["fans"]["fan%d_rpm" % idx] = round(val)
        out["found"].append("Fan speed: LHM %s = %d RPM" % (name, round(val)))
    return out


def _powershell_exe(which=shutil.which):
    return which("powershell") or which("pwsh") or which("powershell.exe")


class WindowsProvider(BaseProvider):
    name = "windows"
    display_name = "Windows CIM / PowerShell (+ optional LibreHardwareMonitor)"

    def __init__(self, config=None, which=None, run=None):
        super().__init__(config)
        self._which = which or shutil.which
        self._run = run or subprocess.run

    def _ps(self, script, timeout=12):
        exe = _powershell_exe(self._which)
        if not exe:
            return None
        try:
            res = self._run(
                [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True, text=True, timeout=timeout,
            )
            if res.returncode != 0:
                return None
            return res.stdout or ""
        except Exception:
            return None

    def _read_gpu_smi(self, sample):
        if not self.config.get("include_gpu", True) or not self.config.get("query_nvidia_smi", True):
            return
        if sample.temps.get("gpu_c") is not None:
            return
        smi = self._which("nvidia-smi")
        if not smi:
            return
        try:
            res = self._run([smi, "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                            capture_output=True, text=True, timeout=4)
            lines = [x.strip() for x in (res.stdout or "").splitlines() if x.strip()]
            if res.returncode == 0 and lines:
                val = float(lines[0].split(",")[0])
                if -40.0 <= val <= 200.0:
                    sample.temps["gpu_c"] = val
        except Exception:
            pass

    def read(self) -> RawSample:
        sample = RawSample()
        batt = parse_battery_json(self._ps(BATTERY_PS) or "")
        sample.soc = batt["soc"]
        sample.state = batt["state"]
        sample.ac = batt["ac"]
        sample.volts = batt["volts"]
        sample.energy_wh = batt["energy_wh"]
        sample.full_wh = batt["full_wh"]
        lhm = parse_lhm_json(self._ps(LHM_PS) or "")
        for key in TEMP_KEYS:
            if lhm["temps"].get(key) is not None:
                sample.temps[key] = lhm["temps"][key]
        if self.config.get("include_fans", True):
            for key in FAN_KEYS:
                if lhm["fans"].get(key) is not None:
                    sample.fans[key] = lhm["fans"][key]
        self._read_gpu_smi(sample)
        return sample

    def probe(self):
        sample = self.read()
        found, missing, notes = [], [], []
        exe = _powershell_exe(self._which)
        if not exe:
            missing.append("PowerShell (required for battery queries on Windows)")
        batt = parse_battery_json(self._ps(BATTERY_PS) or "")
        if batt["soc"] is not None or batt["state"]:
            detail = []
            if batt["soc"] is not None:
                detail.append("%.0f%%" % batt["soc"])
            if batt["state"]:
                detail.append(batt["state"])
            if batt["ac"] is not None:
                detail.append("on AC" if batt["ac"] else "on battery")
            found.append("Battery%s: %s" % (" (" + batt["name"] + ")" if batt["name"] else "", ", ".join(detail)))
        else:
            missing.append("battery (Win32_Battery returned no data)")
        lhm = parse_lhm_json(self._ps(LHM_PS) or "")
        found.extend(lhm["found"])
        if not lhm["found"]:
            notes.append("Temperature/fan sensors on Windows need LibreHardwareMonitor running with WMI enabled (optional); without it only battery (+ NVIDIA GPU via nvidia-smi) are logged.")
            missing.append("CPU / NVMe / fan sensors (optional LibreHardwareMonitor WMI not detected)")
        if sample.temps.get("gpu_c") is None and self.config.get("include_gpu", True):
            if not self._which("nvidia-smi"):
                missing.append("GPU temperature (nvidia-smi not found and no LHM GPU sensor)")
        notes.append("Windows provider is implemented but requires community testing on real hardware.")
        return probe_result(self.name, self.display_name, "windows", sample, found, missing, notes)
