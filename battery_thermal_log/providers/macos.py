"""macOS provider.

Battery and AC state come from `pmset -g batt` (with optional `ioreg` for
voltage / energy estimates). CPU temperature is best-effort via the optional
`osx-cpu-temp` helper (Intel-only; it returns 0.0 on Apple Silicon, which is
ignored) and GPU temperature via `nvidia-smi` if present. Fans and NVMe SMART
sensors are not exposed without extra privileged tools, so those columns stay
blank rather than failing.
"""

from __future__ import annotations

import re
import shutil
import subprocess

from .base import BaseProvider, RawSample, probe_result
from ..schema import FAN_KEYS, TEMP_KEYS

PMSET_DRAW_RE = re.compile(r"Now drawing from '([^']+)'")
PMSET_BATT_RE = re.compile(r"(\d+)%;\s*([^\n]+)")


def parse_pmset(text):
    """Parse output of `pmset -g batt`."""
    out = {"soc": None, "state": "", "ac": None}
    if not text:
        return out
    m = PMSET_DRAW_RE.search(text)
    if m:
        source = m.group(1).lower()
        if "ac" in source:
            out["ac"] = 1
        elif "battery" in source:
            out["ac"] = 0
    m = PMSET_BATT_RE.search(text)
    if m:
        try:
            out["soc"] = float(m.group(1))
        except ValueError:
            pass
        rest = m.group(2).strip().lower()
        if "not charging" in rest or "not charg" in rest or "ac attached" in rest:
            out["state"] = "not charging"
        elif "discharg" in rest:
            out["state"] = "discharging"
        elif "charged" in rest or re.search(r"\bfull\b", rest):
            out["state"] = "full"
        elif "finish" in rest and "charg" in rest:
            out["state"] = "charging"
        elif "charg" in rest and "not" not in rest:
            out["state"] = "charging"
        else:
            out["state"] = rest.split(";")[0].strip()
    if out["state"]:
        if out["ac"] is None:
            if out["state"] in ("charging", "full", "not charging"):
                out["ac"] = 1
            elif out["state"] == "discharging":
                out["ac"] = 0
    elif out["ac"] is not None:
        soc = out["soc"]
        if out["ac"] == 1:
            out["state"] = "full" if soc is not None and soc >= 100 else "charging"
        else:
            out["state"] = "discharging"
    return out


def parse_ioreg(text):
    """Extract voltage and capacity estimates from `ioreg -rn AppleSmartBattery -w0`."""
    out = {"volts": None, "energy_wh": None, "full_wh": None}
    if not text:
        return out

    def get(name):
        m = re.search(r'"%s"\s*=\s*(\d+)' % re.escape(name), text)
        return int(m.group(1)) if m else None

    voltage_mv = get("Voltage")
    raw_cur = get("AppleRawCurrentCapacity")
    raw_max = get("AppleRawMaxCapacity")
    if voltage_mv is not None and 3000 <= voltage_mv <= 30000:
        out["volts"] = voltage_mv / 1000.0
        if raw_cur is not None and raw_max is not None and raw_max > 0:
            volts = voltage_mv / 1000.0
            e = (raw_cur / 1000.0) * volts
            f = (raw_max / 1000.0) * volts
            if 1.0 <= f <= 300.0 and 0.0 <= e <= f * 1.25:
                out["energy_wh"] = e
                out["full_wh"] = f
    return out


def parse_temp_output(text):
    if not text:
        return None
    m = re.search(r"(-?\d+(?:\.\d+)?)", text)
    if not m:
        return None
    try:
        v = float(m.group(1))
    except ValueError:
        return None
    # Apple Silicon tools such as osx-cpu-temp return 0.0°C when the Intel
    # sensor keys are absent; reject impossible readings rather than logging 0.
    return v if 0.0 < v <= 150.0 else None


class MacOSProvider(BaseProvider):
    name = "macos"
    display_name = "macOS pmset / ioreg / optional helpers"

    def __init__(self, config=None, which=None, run=None):
        super().__init__(config)
        self._which = which or shutil.which
        self._run = run or subprocess.run
        self.notes = []

    def _cmd(self, cmd, timeout=8):
        try:
            res = self._run(cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode != 0:
                return None
            return res.stdout or ""
        except Exception:
            return None

    def _read_gpu_smi(self, sample):
        if not self.config.get("include_gpu", True) or not self.config.get("query_nvidia_smi", True):
            return
        smi = self._which("nvidia-smi")
        if not smi:
            return
        out = self._cmd([smi, "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"], timeout=4)
        if out:
            try:
                val = float(out.strip().splitlines()[0].split(",")[0])
                if -40.0 <= val <= 200.0:
                    sample.temps["gpu_c"] = val
            except (ValueError, IndexError):
                pass

    def read(self) -> RawSample:
        sample = RawSample()
        pmset = self._cmd(["pmset", "-g", "batt"])
        info = parse_pmset(pmset or "")
        sample.soc = info["soc"]
        sample.state = info["state"]
        sample.ac = info["ac"]
        io = self._cmd(["ioreg", "-rn", "AppleSmartBattery", "-w0"])
        extra = parse_ioreg(io or "")
        sample.volts = extra["volts"]
        sample.energy_wh = extra["energy_wh"]
        sample.full_wh = extra["full_wh"]
        # Optional CPU temperature helper.
        helper = self._which("osx-cpu-temp")
        if helper:
            val = parse_temp_output(self._cmd([helper], timeout=4))
            if val is not None:
                sample.temps["cpu_c"] = val
        self._read_gpu_smi(sample)
        return sample

    def probe(self):
        sample = self.read()
        found, missing = [], []
        notes = []
        if sample.soc is not None or sample.state:
            detail = []
            if sample.soc is not None:
                detail.append("%.0f%%" % sample.soc)
            if sample.state:
                detail.append(sample.state)
            if sample.ac is not None:
                detail.append("on AC" if sample.ac else "on battery")
            found.append("Battery (pmset): " + ", ".join(detail))
        else:
            missing.append("battery (pmset -g batt returned no battery data)")
        if sample.volts is not None:
            found.append("Battery voltage / energy estimates (ioreg)")
        cpu_helper = self._which("osx-cpu-temp")
        if sample.temps.get("cpu_c") is not None:
            found.append("CPU temperature: osx-cpu-temp = %.1f°C" % sample.temps["cpu_c"])
        elif cpu_helper:
            missing.append("CPU temperature (`osx-cpu-temp` returned no usable reading — it is Intel-only and reports 0.0 on Apple Silicon)")
        else:
            missing.append("CPU temperature (optional `osx-cpu-temp` is Intel-only; macOS has no generic built-in sensor API)")
        if sample.temps.get("gpu_c") is not None:
            found.append("GPU temperature: nvidia-smi = %.1f°C" % sample.temps["gpu_c"])
        elif self.config.get("include_gpu", True):
            missing.append("GPU temperature (nvidia-smi not found or unavailable; Apple Silicon GPUs are not supported)")
        if self.config.get("include_fans", True):
            missing.append("Fan speeds (requires an SMC helper; not available in this provider yet)")
        missing.append("NVMe temperatures (requires smartctl/sudo; omitted)")
        notes.append("macOS battery/AC/voltage verified on Apple Silicon M1; thermal/fan helpers remain optional and experimental.")
        return probe_result(self.name, self.display_name, "macos", sample, found, missing, notes)

    def boot_id(self):
        out = self._cmd(["sysctl", "-n", "kern.boottime"], timeout=4)
        return out.strip() if out else None
