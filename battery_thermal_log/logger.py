"""Append one battery/thermal sample to the CSV log.

Runs once per invocation (normally from a scheduler every minute). The CSV is
fsynced on every row and state.json is replaced atomically.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

from . import paths, schema
from .providers import create_provider, provider_choices
from .providers.base import RawSample


def now_local():
    return dt.datetime.now().astimezone()


def _num(value, digits):
    if value is None:
        return ""
    try:
        return ("%." + str(digits) + "f") % float(value)
    except (TypeError, ValueError):
        return ""


def build_row(sample: RawSample, epoch, watts, event=""):
    cols = []
    # Floor to whole seconds so a freshly logged row is never "in the future"
    # relative to a dashboard generated in the same second.
    cols.append(str(int(float(epoch))))
    iso = sample.__dict__.get("iso") or dt.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")
    cols.append(iso)
    if sample.soc is None:
        cols.append("")
    else:
        cols.append("%.0f" % round(float(sample.soc)))
    cols.append(_num(sample.volts, 3))
    cols.append(_num(watts, 2))
    cols.append("" if sample.ac is None else ("1" if sample.ac else "0"))
    cols.append((sample.state or "").strip().lower())
    cols.append(_num(sample.energy_wh, 3))
    cols.append(_num(sample.full_wh, 3))
    cols.append(event or "")
    for key in schema.TEMP_KEYS:
        cols.append(_num(sample.temps.get(key), 1))
    for key in schema.FAN_KEYS:
        v = sample.fans.get(key)
        cols.append("" if v is None else "%.0f" % round(float(v)))
    return cols


@contextlib.contextmanager
def _exclusive_lock(path, timeout=15.0):
    """Serialize logger writers across processes using a sidecar lock file."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out waiting for logger lock %s" % lock_path)
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _load_state(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path, state):
    tmp = str(path) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _append_row(csv_path, row):
    need_header = schema.ensure_csv_file(csv_path)
    # If a previous crash left a partial last line without a newline, add one
    # before appending so the new row starts on its own line.
    prefix_newline = False
    if not need_header:
        try:
            if os.path.getsize(csv_path) > 0:
                with open(csv_path, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    prefix_newline = f.read(1) != b"\n"
        except OSError:
            prefix_newline = False
    line = ",".join(_escape_cell(v) for v in row) + "\n"
    with open(csv_path, "a", newline="") as f:
        if prefix_newline:
            f.write("\n")
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def _escape_cell(value):
    text = "" if value is None else str(value)
    if any(ch in text for ch in (",", '"', "\n", "\r")):
        return '"' + text.replace('"', '""') + '"'
    return text


def log_once(provider, data_dir, config=None, now=None, csv_path=None, state_path=None, force=False):
    """Read one sample from provider, append it to CSV, update state.json.

    Returns a dict with at least ``written`` (bool) and ``reason`` when skipped.
    """
    cfg = config or {}
    data_dir = Path(os.path.expanduser(str(data_dir)))
    csv_file = Path(csv_path) if csv_path else data_dir / "samples.csv"
    state_file = Path(state_path) if state_path else data_dir / "state.json"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Refuse unknown CSV headers before touching the provider; re-check under
    # the lock below so legacy migration stays serialized with appends.
    if csv_file.exists() and csv_file.stat().st_size > 0:
        if schema.inspect_header(str(csv_file)) == "unknown":
            raise schema.SchemaError("Unrecognized CSV header in %s; refusing to append." % csv_file)

    sample = provider.read()
    if not isinstance(sample, RawSample):
        raise TypeError("provider.read() must return a RawSample")
    if not sample.has_any_data():
        return {"written": False, "reason": "no readable battery or sensor data"}

    # Serialize the header/state/append/save sequence across concurrent runs
    # (e.g. a systemd timer firing during setup verification).
    with _exclusive_lock(str(csv_file) + ".lock"):
        # Refuse to append to an unrecognized CSV; migrate the legacy header once.
        if csv_file.exists() and csv_file.stat().st_size > 0:
            status = schema.inspect_header(str(csv_file))
            if status == "legacy":
                mig = schema.migrate_csv(str(csv_file), backup=True)
                print("battery-log: migrated legacy CSV header to canonical names; backup: %s" % mig.get("backup"), file=sys.stderr)
            elif status == "unknown":
                raise schema.SchemaError("Unrecognized CSV header in %s; refusing to append." % csv_file)

        now_dt = now or now_local()
        if now_dt.tzinfo is None:
            now_dt = now_dt.astimezone()
        epoch = now_dt.timestamp()
        state = _load_state(state_file)
        first_run = not state
        boot_id = provider.boot_id() or ""
        prev_boot = state.get("boot_id") or ""
        new_boot = bool(boot_id) and bool(prev_boot) and boot_id != prev_boot
        event = ""
        if boot_id:
            if not prev_boot:
                if first_run:
                    state["boot_index"] = max(1, int(state.get("boot_index", 0) or 0))
                else:
                    state["boot_index"] = int(state.get("boot_index", 0) or 0) + 1
                state["boot_id"] = boot_id
            elif new_boot:
                state["boot_index"] = int(state.get("boot_index", 0)) + 1
                state["boot_id"] = boot_id
                if not first_run:
                    try:
                        clean = provider.prev_boot_clean()
                    except Exception:
                        clean = None
                    event = "boot_clean" if clean is True else ("boot_unclean" if clean is False else "boot")

        last_e = state.get("last_energy")
        last_t = state.get("last_epoch")
        if not new_boot and not force and last_t is not None:
            try:
                delta_t = epoch - float(last_t)
            except (TypeError, ValueError):
                delta_t = None
            if delta_t is not None and abs(delta_t) < 20:
                return {"written": False, "reason": "already sampled less than 20 seconds ago"}

        watts = None
        if sample.energy_wh is not None and last_e is not None and last_t is not None and not new_boot:
            try:
                span = epoch - float(last_t)
                if 20 <= span <= 180:
                    watts = (float(last_e) - float(sample.energy_wh)) / (span / 3600.0)
                    if abs(watts) > 300:
                        watts = None
            except (TypeError, ValueError):
                watts = None

        # build_row formats ISO from the sample; attach the exact local timestamp.
        sample.iso = now_dt.isoformat(timespec="seconds")
        row = build_row(sample, epoch, watts, event)
        _append_row(str(csv_file), row)

        state.update({
            "last_epoch": epoch,
            "last_energy": sample.energy_wh,
            "last_soc": sample.soc,
        })
        _save_state(str(state_file), state)
        return {
            "written": True,
            "epoch": epoch,
            "iso": sample.iso,
            "watts": watts,
            "event": event,
            "csv": str(csv_file),
            "state": str(state_file),
            "row": row,
            "sample": sample,
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Append one battery/thermal sample to the CSV log.")
    parser.add_argument("--data-dir", default=None, help="override the data directory")
    parser.add_argument("--config", default=None, help="path to config.json")
    parser.add_argument("--provider", choices=list(provider_choices()), default="auto", help="sensor provider (default: auto)")
    parser.add_argument("--csv", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--state", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--print-row", action="store_true", help="print the appended CSV row to stdout")
    args = parser.parse_args(argv)
    try:
        cfg = paths.load_config(args.config)
        if args.data_dir:
            cfg["data_dir"] = str(Path(os.path.expanduser(args.data_dir)))
        provider = create_provider(args.provider, cfg)
        result = log_once(provider, cfg["data_dir"], config=cfg, csv_path=args.csv, state_path=args.state)
        if args.print_row and result.get("written"):
            print(",".join(result["row"]))
        if not result.get("written"):
            print("battery-log: skipped (%s)" % result.get("reason", "no data"), file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI should print a clean error
        print("battery-log: error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
