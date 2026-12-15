"""Linux provider: auto-discovers battery, AC, hwmon temperatures, fans and GPU.

No hardware names or PCI slots are hardcoded. Sensors are found by hwmon chip
name (coretemp, k10temp, nvme, amdgpu, iwlwifi, pch_*, fan inputs, ...) and
the battery/AC supplies are found by their sysfs ``type``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .base import BaseProvider, RawSample, probe_result
from ..schema import FAN_KEYS, TEMP_KEYS

PCI_RE = re.compile(r"([0-9a-fA-F]{4}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-9a-fA-F])")

TEMP_LABELS = {
    "cpu_c": "CPU package",
    "gpu_c": "GPU",
    "pch_c": "PCH / chipset",
    "wifi_c": "WiFi",
    "nvme_1_c": "NVMe 1",
    "nvme_2_c": "NVMe 2",
    "nvme_3_c": "NVMe 3",
}
FAN_LABELS = {"fan1_rpm": "Fan 1", "fan2_rpm": "Fan 2"}

CLEAN_BOOT_MARKERS = (
    "reached target poweroff", "reached target halt", "powering off",
    "finished systemd-poweroff", "reached target reboot",
    "finished systemd-reboot", "journal stopped",
)


class LinuxProvider(BaseProvider):
    name = "linux"
    display_name = "Linux sysfs / hwmon"

    def __init__(self, config=None, sysfs_root=None, proc_root=None, which=None, run=None):
        super().__init__(config)
        cfg = self.config
        self.root = Path(cfg.get("sysfs_root") or sysfs_root or "/sys")
        self.proc = Path(cfg.get("proc_root") or proc_root or "/proc")
        self._which = which or shutil.which
        self._run = run or subprocess.run
        self.battery_dir = None
        self.ac_dir = None
        self.temp_map = {}
        self.fan_map = {}
        self.nvidia = None
        self.smi_path = None
        self.notes = []
        self.found = []
        self.missing = []
        self.discovery_notes = []
        self._discover()

    # ---------- low-level readers ----------
    @staticmethod
    def _read(path):
        try:
            value = Path(path).read_text(encoding="utf-8", errors="ignore").strip()
            return value or None
        except OSError:
            return None

    def _num(self, path, scale=1.0):
        text = self._read(path)
        if text is None:
            return None
        try:
            return float(text) / scale
        except ValueError:
            return None

    @staticmethod
    def _plausible_temp(v):
        return v if (v is not None and -40.0 <= v <= 200.0) else None

    # ---------- discovery ----------
    def _discover(self):
        cfg = self.config
        ps = self.root / "class" / "power_supply"
        batteries, mains = [], []
        if ps.is_dir():
            try:
                dirs = sorted(ps.iterdir(), key=lambda p: p.name)
            except OSError:
                dirs = []
            for p in dirs:
                typ = self._read(p / "type")
                if typ == "Battery":
                    batteries.append(p)
                elif typ == "Mains":
                    mains.append(p)
        want_bat = cfg.get("battery_name")
        if want_bat:
            batteries = [p for p in batteries if p.name == want_bat]
        want_ac = cfg.get("ac_name")
        if want_ac:
            mains = [p for p in mains if p.name == want_ac]
        self.battery_dir = batteries[0] if batteries else None
        self.ac_dir = mains[0] if mains else None
        if self.battery_dir:
            self.found.append("Battery: %s" % self.battery_dir.name)
        else:
            self.missing.append("battery (no power_supply device with type=Battery)")
        if self.ac_dir:
            self.found.append("AC adapter: %s" % self.ac_dir.name)
        else:
            self.discovery_notes.append("No AC adapter with type=Mains found; AC state is inferred from charging status.")

        self._discover_hwmon()
        self._discover_thermal_zone_fallback()
        self._discover_gpu()
        self._discover_fans()

    def _hwmon_entries(self):
        entries = []
        base = self.root / "class" / "hwmon"
        if not base.is_dir():
            return entries
        try:
            dirs = sorted(base.glob("hwmon*"), key=lambda p: p.name)
        except OSError:
            return entries
        for h in dirs:
            chip = self._read(h / "name") or ""
            temps = []
            for inp in sorted(h.glob("temp*_input")):
                stem = inp.name[:-6]
                label = self._read(h / (stem + "_label")) or ""
                temps.append({"path": inp, "label": label, "chip": chip})
            fans = []
            for inp in sorted(h.glob("fan*_input")):
                stem = inp.name[:-6]
                label = self._read(h / (stem + "_label")) or stem
                fans.append({"path": inp, "chip": chip, "label": label})
            try:
                devpath = os.path.realpath(str(h / "device"))
            except OSError:
                devpath = ""
            entries.append({"path": h, "chip": chip, "temps": temps, "fans": fans, "devpath": devpath})
        return entries

    @staticmethod
    def _pick_temp(entries, chip_pred, label_priority=()):
        candidates = [t for e in entries if chip_pred(e["chip"]) for t in e["temps"]]
        if not candidates:
            return None
        for want in label_priority:
            for t in candidates:
                if (t["label"] or "").strip().lower() == want.lower():
                    return t
        return candidates[0]

    def _set_temp(self, key, entry, desc):
        if entry is None or key in self.temp_map:
            return
        self.temp_map[key] = {"path": entry["path"], "scale": 1000.0, "desc": desc}

    def _discover_hwmon(self):
        entries = self._hwmon_entries()
        # CPU: coretemp (Intel), k10temp/zenpower (AMD), arm/other cpu thermal chips.
        for chips, labels, desc in (
            (("coretemp",), ("package id 0", "package id"), "coretemp Package"),
            (("k10temp", "zenpower"), ("tdie", "tctl", "package id 0"), "k10temp Tdie/Tctl"),
            (("cpu_thermal", "cpu-thermal", "soc_thermal", "soc-thermal"), (), "CPU thermal"),
        ):
            hit = self._pick_temp(entries, lambda c, chips=chips: c.lower() in chips, labels)
            if hit:
                lbl = hit["label"] or hit["chip"] or "temp"
                self._set_temp("cpu_c", hit, "%s:%s (%s)" % (hit["chip"], lbl, desc))
                break
        # PCH / chipset.
        hit = self._pick_temp(entries, lambda c: c.lower().startswith("pch_"))
        if hit:
            self._set_temp("pch_c", hit, "%s %s" % (hit["chip"], hit["label"] or "temp1"))
        # WiFi.
        hit = self._pick_temp(entries, lambda c: bool(re.match(r"^(iwlwifi|ath|mt76|mt79|rtw|rtl|brcm|wl)", c.lower())))
        if hit:
            self._set_temp("wifi_c", hit, "%s %s" % (hit["chip"], hit["label"] or "temp1"))
        # GPU hwmon fallback (nvidia-smi may override in read()).
        hit = self._pick_temp(entries, lambda c: c.lower() in ("amdgpu", "nouveau", "nvidia", "radeon"), ("edge", "temp1"))
        if hit:
            self._set_temp("gpu_c", hit, "%s %s" % (hit["chip"], hit["label"] or "temp1"))
        # NVMe drives: find composite temp per PCI slot, sorted, up to 3.
        nvme = []
        for e in entries:
            if e["chip"].lower() != "nvme":
                continue
            # Use the LAST PCI address in the device realpath: the first one is
            # the upstream root-port bridge, the last is the NVMe device itself.
            matches = list(PCI_RE.finditer(e["devpath"] or ""))
            slot = matches[-1].group(0).lower() if matches else e["path"].name
            comp = None
            for t in e["temps"]:
                if (t["label"] or "").strip().lower() == "composite":
                    comp = t
                    break
            if comp is None and e["temps"]:
                comp = e["temps"][0]
            if comp is not None:
                nvme.append((slot, comp))
        nvme.sort(key=lambda item: item[0])
        seen_slots = set()
        uniq = []
        for slot, comp in nvme:
            if slot in seen_slots:
                continue
            seen_slots.add(slot)
            uniq.append((slot, comp))
        for idx, (slot, comp) in enumerate(uniq[:3], start=1):
            key = "nvme_%d_c" % idx
            short_slot = slot.split(":")[-2] + ":" + slot.split(":")[-1] if ":" in slot else slot
            self._set_temp(key, comp, "nvme Composite (%s)" % short_slot)
        if len(uniq) > 3:
            self.discovery_notes.append("Found %d NVMe sensors; logging the first 3." % len(uniq))

    def _discover_thermal_zone_fallback(self):
        if "cpu_c" in self.temp_map:
            return
        tz = self.root / "class" / "thermal"
        if not tz.is_dir():
            return
        wanted = ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "soc_thermal", "soc-thermal", "cpu")
        try:
            zones = sorted(tz.glob("thermal_zone*"))
        except OSError:
            return
        for z in zones:
            typ = (self._read(z / "type") or "").lower()
            if typ in wanted:
                self.temp_map["cpu_c"] = {"path": z / "temp", "scale": 1000.0, "desc": "thermal_zone %s" % (self._read(z / "type") or typ)}
                return

    def _discover_gpu(self):
        if not self.config.get("include_gpu", True):
            self.discovery_notes.append("GPU temperature logging is disabled in config.")
            return
        # Find NVIDIA PCI VGA/3D device (vendor 0x10de, class 0x03xxxx) without hardcoding a slot.
        pci_root = self.root / "bus" / "pci" / "devices"
        nvidia_devs = []
        if pci_root.is_dir():
            try:
                for dev in sorted(pci_root.iterdir(), key=lambda p: p.name):
                    vendor = (self._read(dev / "vendor") or "").lower()
                    klass = (self._read(dev / "class") or "").lower()
                    if vendor == "0x10de" and klass.startswith("0x03"):
                        nvidia_devs.append(dev)
            except OSError:
                pass
        self.nvidia = nvidia_devs[0] if nvidia_devs else None
        smi = self._which("nvidia-smi")
        self.smi_path = smi if (self.nvidia or smi) else None
        if smi and self.config.get("query_nvidia_smi", True):
            self.discovery_notes.append("NVIDIA GPU temperature uses nvidia-smi only while the GPU is not suspended.")
        elif smi:
            self.smi_path = None
            self.discovery_notes.append("nvidia-smi found but query_nvidia_smi is disabled in config.")

    def _discover_fans(self):
        if not self.config.get("include_fans", True):
            self.discovery_notes.append("Fan logging is disabled in config.")
            return
        candidates = []
        for e in self._hwmon_entries():
            chip = e["chip"].lower()
            if chip in ("hp", "hp-wmi"):
                prio = 0
            elif chip in ("asus", "asus-ec-sensors", "thinkpad", "dell_smm", "applesmc", "acpi_fan", "nct6775", "it87", "nct6683"):
                prio = 1
            else:
                prio = 2
            for f in e["fans"]:
                candidates.append((prio, e["chip"], f["label"], f["path"]))
        candidates.sort(key=lambda x: (x[0], x[1], x[2], str(x[3])))
        seen = set()
        chosen = []
        for prio, chip, label, path in candidates:
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            chosen.append((chip, label, path))
        for idx, (chip, label, path) in enumerate(chosen[:2], start=1):
            self.fan_map["fan%d_rpm" % idx] = {"path": path, "desc": "%s %s" % (chip, label)}

    # ---------- reading ----------
    def _read_battery(self, sample):
        b = self.battery_dir
        if b is None:
            return
        soc = self._num(b / "capacity")
        volts_raw = self._num(b / "voltage_now")
        if volts_raw is None:
            volts_raw = self._num(b / "voltage_min_design")
        volts = None
        if volts_raw is not None:
            volts = volts_raw / 1_000_000.0 if volts_raw > 100 else volts_raw
        e_raw = self._num(b / "energy_now")
        f_raw = self._num(b / "energy_full")
        e_wh = e_raw / 1_000_000.0 if e_raw is not None else None
        f_wh = f_raw / 1_000_000.0 if f_raw is not None else None
        if e_wh is None:
            charge_now = self._num(b / "charge_now")
            charge_full = self._num(b / "charge_full")
            if charge_now is not None and volts is not None:
                e_wh = charge_now / 1_000_000.0 * volts
            if charge_full is not None and volts is not None:
                f_wh = charge_full / 1_000_000.0 * volts
        if soc is None and e_wh is not None and f_wh not in (None, 0):
            soc = 100.0 * e_wh / f_wh
        if f_wh is None and e_wh is not None and soc not in (None, 0):
            f_wh = e_wh * 100.0 / soc
        state = (self._read(b / "status") or "").lower()
        ac_raw = self._read(self.ac_dir / "online") if self.ac_dir is not None else None
        if ac_raw == "1":
            ac = 1
        elif ac_raw == "0":
            ac = 0
        else:
            ac = 1 if state in ("charging", "full") else 0
        if not state:
            state = "charging" if ac and (soc is not None and soc < 100) else ("full" if ac and soc is not None and soc >= 100 else "discharging")
        sample.soc = soc
        sample.volts = volts
        sample.energy_wh = e_wh
        sample.full_wh = f_wh
        sample.state = state
        sample.ac = ac

    def _read_gpu_smi(self, sample):
        if not self.smi_path:
            return
        if self.nvidia is not None:
            status = self._read(self.nvidia / "power" / "runtime_status")
            if status == "suspended":
                return  # never wake a suspended NVIDIA GPU just to sample temperature
        try:
            res = self._run(
                [self.smi_path, "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=4,
            )
            lines = [x.strip() for x in (res.stdout or "").splitlines() if x.strip()]
            if res.returncode == 0 and lines:
                val = float(lines[0].split(",")[0])
                if self._plausible_temp(val) is not None:
                    sample.temps["gpu_c"] = val
        except Exception:
            pass

    def read(self) -> RawSample:
        sample = RawSample()
        self._read_battery(sample)
        for key, meta in self.temp_map.items():
            v = self._num(meta["path"], meta["scale"])
            sample.temps[key] = self._plausible_temp(v)
        # nvidia-smi overrides hwmon GPU if available & awake
        if self.config.get("include_gpu", True) and self.config.get("query_nvidia_smi", True):
            self._read_gpu_smi(sample)
        for key, meta in self.fan_map.items():
            v = self._num(meta["path"])
            if v is not None and 0 <= v <= 30000:
                sample.fans[key] = round(v)
        return sample

    def probe(self):
        sample = self.read()
        found = []
        missing = list(self.missing)
        notes = list(self.discovery_notes)
        if self.battery_dir:
            detail = []
            if sample.soc is not None:
                detail.append("%.0f%%" % sample.soc)
            if sample.state:
                detail.append(sample.state)
            if sample.volts is not None:
                detail.append("%.2f V" % sample.volts)
            found.append("Battery: %s (%s)" % (self.battery_dir.name, ", ".join(detail) if detail else "readable"))
        if self.ac_dir:
            found.append("AC adapter: %s (online=%s)" % (self.ac_dir.name, sample.ac))
        for key in TEMP_KEYS:
            meta = self.temp_map.get(key)
            if meta:
                v = sample.temps.get(key)
                found.append("%s: %s%s" % (TEMP_LABELS.get(key, key), meta["desc"], "" if v is None else " = %.1f°C" % v))
            elif key == "gpu_c":
                if not self.config.get("include_gpu", True):
                    missing.append("GPU temperature (disabled in config)")
            else:
                missing.append("%s temperature" % TEMP_LABELS.get(key, key))
        if self.config.get("include_gpu", True):
            gv = sample.temps.get("gpu_c")
            if gv is not None:
                found.append("GPU temperature: %s = %.1f°C" % ("nvidia-smi" if self.smi_path else "hwmon", gv))
            elif self.smi_path:
                notes.append("GPU via nvidia-smi is sampled only while the GPU is awake; no reading right now (GPU suspended or busy).")
            elif "gpu_c" not in self.temp_map:
                missing.append("GPU temperature (no nvidia-smi or amdgpu/nouveau hwmon sensor found; optional)")
        for key in FAN_KEYS:
            meta = self.fan_map.get(key)
            if meta:
                v = sample.fans.get(key)
                found.append("%s: %s%s" % (FAN_LABELS.get(key, key), meta["desc"], "" if v is None else " = %s RPM" % v))
            elif self.config.get("include_fans", True):
                missing.append("%s speed (no hwmon fan*_input found)" % FAN_LABELS.get(key, key))
        return probe_result(self.name, self.display_name, "linux", sample, found, missing, notes)

    def boot_id(self):
        return self._read(self.proc / "sys" / "kernel" / "random" / "boot_id")

    def prev_boot_clean(self):
        try:
            out = self._run(
                ["journalctl", "-b", "-1", "-o", "cat", "--no-pager", "-n", "200"],
                capture_output=True, text=True, timeout=20,
            ).stdout.lower()
        except Exception:
            return None
        if not out.strip():
            return None
        return any(m in out for m in CLEAN_BOOT_MARKERS)
