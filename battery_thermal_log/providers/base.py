"""Shared provider interface and sample container."""

from __future__ import annotations

from dataclasses import dataclass, field

TEMP_KEYS = ["cpu_c", "gpu_c", "pch_c", "wifi_c", "nvme_1_c", "nvme_2_c", "nvme_3_c"]
FAN_KEYS = ["fan1_rpm", "fan2_rpm"]


@dataclass
class RawSample:
    """One provider reading, before watt/boot/state calculations."""

    soc: float | None = None
    volts: float | None = None
    ac: int | None = None
    state: str = ""
    energy_wh: float | None = None
    full_wh: float | None = None
    temps: dict = field(default_factory=lambda: {k: None for k in TEMP_KEYS})
    fans: dict = field(default_factory=lambda: {k: None for k in FAN_KEYS})
    iso: str = ""

    def has_any_data(self):
        if self.soc is not None or self.volts is not None or self.energy_wh is not None:
            return True
        if any(v is not None for v in self.temps.values()):
            return True
        if any(v is not None for v in self.fans.values()):
            return True
        return False


class BaseProvider:
    name = "base"
    display_name = "Base provider"

    def __init__(self, config=None):
        self.config = config or {}

    def read(self) -> RawSample:  # pragma: no cover - interface
        raise NotImplementedError

    def probe(self) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def boot_id(self):
        return None

    def prev_boot_clean(self):
        return None


def probe_result(provider_name, display_name, platform, sample, found, missing=None, notes=None):
    return {
        "provider": provider_name,
        "display_name": display_name,
        "platform": platform,
        "sample": sample,
        "found": list(found or []),
        "missing": list(missing or []),
        "notes": list(notes or []),
    }
