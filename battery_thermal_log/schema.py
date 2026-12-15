"""CSV schema, legacy column aliases and migration helpers.

Canonical row layout (19 columns, one sample per minute):

    epoch, iso, soc, volts, watts, ac, state, energy_wh, full_wh, event,
    cpu_c, gpu_c, pch_c, wifi_c, nvme_1_c, nvme_2_c, nvme_3_c,
    fan1_rpm, fan2_rpm

Older files created by the original HP-Omen-specific logger used
``nvme_3b_c, nvme_3c_c, nvme_3d_c`` for the three NVMe slots. Those names are
accepted as aliases everywhere and can be migrated in place (with a backup).
"""

from __future__ import annotations

import csv
import datetime as dt
import os
import shutil

CANONICAL_COLUMNS = [
    "epoch", "iso", "soc", "volts", "watts", "ac", "state", "energy_wh", "full_wh", "event",
    "cpu_c", "gpu_c", "pch_c", "wifi_c", "nvme_1_c", "nvme_2_c", "nvme_3_c",
    "fan1_rpm", "fan2_rpm",
]
LEGACY_COLUMNS = [
    "epoch", "iso", "soc", "volts", "watts", "ac", "state", "energy_wh", "full_wh", "event",
    "cpu_c", "gpu_c", "pch_c", "wifi_c", "nvme_3b_c", "nvme_3c_c", "nvme_3d_c",
    "fan1_rpm", "fan2_rpm",
]
LEGACY_TO_CANONICAL = {"nvme_3b_c": "nvme_1_c", "nvme_3c_c": "nvme_2_c", "nvme_3d_c": "nvme_3_c"}
CANONICAL_TO_LEGACY = {v: k for k, v in LEGACY_TO_CANONICAL.items()}
HEADER = ",".join(CANONICAL_COLUMNS) + "\n"

TEMP_KEYS = ["cpu_c", "gpu_c", "pch_c", "wifi_c", "nvme_1_c", "nvme_2_c", "nvme_3_c"]
FAN_KEYS = ["fan1_rpm", "fan2_rpm"]


class SchemaError(Exception):
    """Raised when a CSV header cannot be understood or safely migrated."""


def normalize_header(columns):
    return [LEGACY_TO_CANONICAL.get((c or "").strip(), (c or "").strip()) for c in columns]


def canonical_get(row, name):
    """Read a canonical column from a DictReader row, respecting legacy aliases."""
    if name in row:
        return row.get(name)
    legacy = CANONICAL_TO_LEGACY.get(name)
    if legacy and legacy in row:
        return row.get(legacy)
    return None


def read_header(path):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    try:
        with open(path, newline="") as f:
            return next(csv.reader(f))
    except (OSError, StopIteration, csv.Error):
        return None


def inspect_header(path):
    """Return 'missing', 'canonical', 'legacy' or 'unknown'."""
    header = read_header(path)
    if header is None:
        return "missing"
    if header == CANONICAL_COLUMNS:
        return "canonical"
    if normalize_header(header) == CANONICAL_COLUMNS:
        return "legacy"
    return "unknown"


def ensure_csv_file(path):
    """Create an empty CSV with the canonical header if missing. Returns True if created."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return False
    tmp = path + ".header.tmp"
    with open(tmp, "w", newline="") as f:
        f.write(HEADER)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return True


def migrate_csv(path, backup=True, backup_dir=None):
    """Rename legacy NVMe headers to canonical names in place.

    Data rows are unchanged because the column positions are identical. Creates
    a timestamped backup beside the file (or in ``backup_dir``). Returns a dict
    with keys: migrated (bool), status, backup (path or None).
    """
    status = inspect_header(path)
    if status in ("missing", "canonical"):
        return {"migrated": False, "status": status, "backup": None}
    if status != "legacy":
        raise SchemaError(
            "Unsupported CSV header in %s. Expected the canonical or legacy 19-column layout; "
            "refusing to modify the file." % path
        )
    backup_path = None
    if backup:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        name = os.path.basename(path) + ".pre-v2-" + stamp + ".bak"
        folder = backup_dir or os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        backup_path = os.path.join(folder, name)
        shutil.copy2(path, backup_path)
    tmp = path + ".migrate.tmp"
    with open(path, "r", newline="") as src, open(tmp, "w", newline="") as dst:
        first = src.readline()
        if not first:
            raise SchemaError("CSV is empty: %s" % path)
        dst.write(HEADER)
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(tmp, path)
    return {"migrated": True, "status": "migrated", "backup": backup_path}


def csv_row_count(path):
    """Count data rows without parsing values; returns 0 if missing."""
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "rb") as f:
            lines = sum(1 for _ in f)
        return max(0, lines - 1)
    except OSError:
        return 0
