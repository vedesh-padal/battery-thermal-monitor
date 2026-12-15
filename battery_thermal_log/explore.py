"""Interactive temporary explorer for historical battery/thermal CSV ranges.

Run `battery-explore` with no arguments for the menu, or pass --phrase /
--from / --to for non-interactive generation. Uses the same renderer and
template as the default dashboard (battery_thermal_log.dashboard).
"""

from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import dashboard as graph, paths

DEFAULT_CSV = str(paths.default_data_dir() / "samples.csv")
EXPLORE_DIR = str(paths.default_cache_dir() / "explore")
FILE_PREFIX = "battery-explore-"
PRUNE_AGE = 24 * 3600
RES_SPEC_BY_SEC = {60: "1m", 300: "5m", 900: "15m", 3600: "1h"}
RES_SEC_BY_SPEC = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
EXAMPLES = [
    "yesterday", "today", "last 3 days", "last 2 weeks", "last month",
    "December", "Nov", "1 Dec to 5 Dec", "Dec 1–5",
    "2026-11-20..2026-11-25", "14 Dec 22:00 to 15 Dec 06:00",
    "overnight 14 Dec", "all",
]
DATE_HELP = "Use dates like 2026-11-20, 2026-11-20 14:30, '20 Nov 2026' or 'Nov 20 2026 14:30'."


class PhraseError(Exception):
    pass


class HelpRequested(Exception):
    pass


# ---------- terminal helpers ----------
def ask(prompt, default=""):
    try:
        text = input(prompt).strip()
    except EOFError:
        print()
        raise SystemExit(0)
    except KeyboardInterrupt:
        print("\nCancelled.")
        raise SystemExit(0)
    return text if text else default


def ask_yes(prompt, default=True):
    suffix = " [Y/n]: " if default else " [y/N]: "
    ans = ask(prompt + suffix, "").lower()
    if not ans:
        return default
    if ans in ("y", "yes"):
        return True
    if ans in ("n", "no"):
        return False
    print("Please answer y or n.")
    return ask_yes(prompt, default)


def print_examples():
    print("Examples: " + " · ".join(EXAMPLES))


# ---------- scanning ----------
def scan_csv(csv_path, from_t=None, to_t=None):
    info = {"path": csv_path, "exists": os.path.exists(csv_path), "rows": 0, "first_t": None, "last_t": None, "size": 0}
    if not info["exists"]:
        return info
    try:
        info["size"] = os.path.getsize(csv_path)
    except OSError:
        pass
    with open(csv_path, newline="") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            return info
        idx = header.index("epoch") if "epoch" in header else 0
        for row in reader:
            if idx >= len(row):
                continue
            t = graph.fnum(row[idx])
            if t is None:
                continue
            if from_t is not None and t < from_t:
                continue
            if to_t is not None and t > to_t:
                continue
            info["rows"] += 1
            if info["first_t"] is None or t < info["first_t"]:
                info["first_t"] = t
            if info["last_t"] is None or t > info["last_t"]:
                info["last_t"] = t
    return info


# ---------- date & phrase parsing ----------
_TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(am|pm)?$", re.I)
_TIME_ONLY_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?$", re.I)


def parse_time_text(text):
    m = _TIME_RE.match((text or "").strip())
    if not m:
        return None
    h, mi, sec = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
    ampm = (m.group(4) or "").lower()
    if ampm:
        if h < 1 or h > 12:
            return None
        h = h % 12 + (12 if ampm == "pm" else 0)
    if not (0 <= h < 24 and 0 <= mi < 60 and 0 <= sec < 60):
        return None
    return h, mi, sec


def parse_side_info(text):
    """Parse one side of a range/phrase into a small dict, or None."""
    raw = (text or "").strip()
    low = raw.lower()
    if not raw:
        return None
    m = re.fullmatch(r"([A-Za-z]+)(?:\s+(\d{4}))?", low)
    if m and m.group(1) in MONTHS:
        return {"kind": "month", "month": MONTHS[m.group(1)], "year": int(m.group(2)) if m.group(2) else None, "raw": raw}
    if _TIME_ONLY_RE.match(low):
        t = parse_time_text(low)
        if t:
            return {"kind": "time", "time": t, "raw": raw}
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ]+(.+))?", raw)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        tstr = (m.group(4) or "").strip()
        had = bool(tstr)
        t = parse_time_text(tstr) if had else (0, 0, 0)
        if not t:
            raise PhraseError("Could not read the time in '" + raw + "'.")
        return {"kind": "date", "year": y, "month": mo, "day": d, "time": t, "had_time": had, "has_year": True, "raw": raw}
    m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)(?:,?\s+(\d{4}))?(?:,?\s+(.+))?", raw, re.I)
    if m and m.group(2).lower() in MONTHS:
        day, month = int(m.group(1)), MONTHS[m.group(2).lower()]
        year = int(m.group(3)) if m.group(3) else None
        tstr = (m.group(4) or "").strip()
        had = bool(tstr)
        t = parse_time_text(tstr) if had else (0, 0, 0)
        if not t:
            raise PhraseError("Could not read the time in '" + raw + "'.")
        return {"kind": "date", "year": year, "month": month, "day": day, "time": t, "had_time": had, "has_year": year is not None, "raw": raw}
    m = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?(?:,?\s+(.+))?", raw, re.I)
    if m and m.group(1).lower() in MONTHS:
        month, day = MONTHS[m.group(1).lower()], int(m.group(2))
        year = int(m.group(3)) if m.group(3) else None
        tstr = (m.group(4) or "").strip()
        had = bool(tstr)
        t = parse_time_text(tstr) if had else (0, 0, 0)
        if not t:
            raise PhraseError("Could not read the time in '" + raw + "'.")
        return {"kind": "date", "year": year, "month": month, "day": day, "time": t, "had_time": had, "has_year": year is not None, "raw": raw}
    if re.fullmatch(r"\d{1,2}", low):
        d = int(low)
        if 1 <= d <= 31:
            return {"kind": "day", "day": d, "raw": raw}
    return None


def make_local_dt(year, month, day, time_tuple):
    try:
        return dt.datetime(year, month, day, int(time_tuple[0]), int(time_tuple[1]), int(time_tuple[2])).astimezone()
    except ValueError as exc:
        raise PhraseError("Invalid date/time (" + str(exc) + ").")


def make_dt(info, year, end):
    if info.get("had_time"):
        t = info["time"]
    else:
        t = (23, 59, 59) if end else (0, 0, 0)
    y = info["year"] if info.get("has_year") and info.get("year") else year
    return make_local_dt(y, info["month"], info["day"], t)


def full_month(year, month):
    start = make_local_dt(year, month, 1, (0, 0, 0))
    last = calendar.monthrange(year, month)[1]
    end = make_local_dt(year, month, last, (23, 59, 59))
    return start, end


def split_range(text):
    parts = re.split(r"\s+(?:to|through|till|until|thru)\s+|\s*[–—]\s*|\s+-\s+|\s*\.\.\s*", (text or "").strip(), maxsplit=1, flags=re.I)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    return None


def parse_range_phrase(text, ref_now):
    sides = split_range(text)
    if not sides:
        return None
    L = parse_side_info(sides[0])
    R = parse_side_info(sides[1])
    if L is None or R is None:
        raise PhraseError("Couldn't understand one side of the range.")
    if L["kind"] == "month" or R["kind"] == "month":
        if L["kind"] != "month" or R["kind"] != "month":
            raise PhraseError("Range mixes a month name with a specific date in an unsupported way.")
        y1 = L["year"] or R["year"] or ref_now.year
        y2 = R["year"] or y1
        if (y2, R["month"]) < (y1, L["month"]):
            y2 += 1
        start, _ = full_month(y1, L["month"])
        _, end = full_month(y2, R["month"])
        return start, end, False
    if L["kind"] == "time":
        raise PhraseError("Start time needs a date (e.g. '14 Dec 22:00 to 06:00').")
    # R time-only: combine with L's date
    if R["kind"] == "time":
        if L["kind"] not in ("date", "day"):
            raise PhraseError("Couldn't combine that time with a date.")
        if L["kind"] == "day":
            raise PhraseError("Please include a month and day for the start (e.g. '14 Dec 22:00 to 06:00').")
        y = L["year"] if L["has_year"] and L["year"] else ref_now.year
        start = make_dt(L, y, False)
        end = start.replace(hour=R["time"][0], minute=R["time"][1], second=R["time"][2])
        if end <= start:
            end = end + dt.timedelta(days=1)
        return start, end, False
    # fill bare-day side from the other side's month/year
    if L["kind"] == "day" and R["kind"] == "date":
        L = {"kind": "date", "year": None, "month": R["month"], "day": L["day"], "time": (0, 0, 0), "had_time": False, "has_year": False}
    if R["kind"] == "day" and L["kind"] == "date":
        R = {"kind": "date", "year": None, "month": L["month"], "day": R["day"], "time": (0, 0, 0), "had_time": False, "has_year": False}
    if L["kind"] != "date" or R["kind"] != "date":
        raise PhraseError("Couldn't read both ends of the date range.")
    if L["has_year"] and L["year"]:
        yL = L["year"]
    elif R["has_year"] and R["year"]:
        # The end carries the explicit year (e.g. "Dec 30 to Jan 2 2027");
        # if the start is later in the calendar year, it belongs to the year before.
        yL = R["year"] - (1 if (L["month"], L["day"]) > (R["month"], R["day"]) else 0)
    else:
        yL = ref_now.year
    if R["has_year"] and R["year"]:
        yR = R["year"]
    elif L["has_year"] and L["year"]:
        yR = L["year"]
    else:
        yR = yL
    start = make_dt(L, yL, False)
    end = make_dt(R, yR, True)
    # Only roll into the next year when the end month is earlier than the start
    # month (e.g. "Dec 30 to Jan 2"). Same-month reversed ranges are swapped.
    if end < start and not R["has_year"] and (R["month"], R["day"]) < (L["month"], L["day"]) and R["month"] < L["month"]:
        yR = yR + 1
        end = make_dt(R, yR, True)
    if end < start:
        # Swap the dates but keep full-day semantics: a date-only end becomes
        # 23:59:59 and a date-only start becomes 00:00:00.
        new_start = end if R.get("had_time") else end.replace(hour=0, minute=0, second=0, microsecond=0)
        new_end = start if L.get("had_time") else start.replace(hour=23, minute=59, second=59, microsecond=0)
        return new_start, new_end, True
    return start, end, False


def parse_phrase(text, ref_now):
    """Return {'from': epoch|None, 'to': epoch|None, 'swapped': bool} or raise PhraseError."""
    s = re.sub(r"\s+", " ", (text or "").strip())
    low = s.lower()
    if not low:
        raise PhraseError("Empty phrase.")
    if low in ("?", "h", "help", "examples"):
        raise HelpRequested()
    if low in ("all", "everything", "full", "full history", "entire history", "whole history"):
        return {"from": None, "to": None, "swapped": False}
    # overnight [date]
    m = re.fullmatch(r"overnight(?:\s+(.+))?", low)
    if m:
        if m.group(1):
            info = parse_side_info(m.group(1))
            if not info or info["kind"] != "date" or info.get("had_time"):
                raise PhraseError("Couldn't read the date after 'overnight'.")
            base = make_dt(info, info["year"] or ref_now.year, False)
        else:
            base = (ref_now - dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        start = base.replace(hour=22, minute=0, second=0, microsecond=0)
        end = (start + dt.timedelta(hours=8)).replace(hour=6, minute=0, second=0, microsecond=0)
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": False}
    midnight = ref_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if low == "today":
        return {"from": midnight.timestamp(), "to": ref_now.timestamp(), "swapped": False}
    if low == "yesterday":
        start = midnight - dt.timedelta(days=1)
        end = midnight - dt.timedelta(seconds=1)
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": False}
    if low in ("this week", "last week"):
        monday = midnight - dt.timedelta(days=midnight.weekday())
        if low == "this week":
            return {"from": monday.timestamp(), "to": ref_now.timestamp(), "swapped": False}
        start = monday - dt.timedelta(days=7)
        end = monday - dt.timedelta(seconds=1)
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": False}
    if low in ("this month", "last month"):
        y, mth = ref_now.year, ref_now.month
        if low == "this month":
            start, _ = full_month(y, mth)
            return {"from": start.timestamp(), "to": ref_now.timestamp(), "swapped": False}
        if mth == 1:
            y, mth = y - 1, 12
        else:
            mth -= 1
        start, end = full_month(y, mth)
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": False}
    # last/past N units
    m = re.fullmatch(r"(?:last|past)\s+(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|month|months)", low)
    if m:
        n = int(m.group(1))
        if n <= 0:
            raise PhraseError("The number of units must be greater than zero.")
        unit = m.group(2)
        if unit.startswith("m") and unit not in ("mo", "month", "months"):
            delta = dt.timedelta(minutes=n)
        elif unit.startswith("h"):
            delta = dt.timedelta(hours=n)
        elif unit.startswith("d"):
            delta = dt.timedelta(days=n)
        elif unit.startswith("w"):
            delta = dt.timedelta(weeks=n)
        else:
            delta = dt.timedelta(days=30 * n)
        return {"from": (ref_now - delta).timestamp(), "to": ref_now.timestamp(), "swapped": False}
    m = re.fullmatch(r"last\s+(minute|hour|day)", low)
    if m:
        unit = m.group(1)
        delta = dt.timedelta(minutes=1) if unit == "minute" else dt.timedelta(hours=1) if unit == "hour" else dt.timedelta(days=1)
        return {"from": (ref_now - delta).timestamp(), "to": ref_now.timestamp(), "swapped": False}
    # explicit range?
    rng = parse_range_phrase(low, ref_now)
    if rng is not None:
        start, end, swapped = rng
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": swapped}
    # single month or date
    info = parse_side_info(low)
    if info is None:
        raise PhraseError("Couldn't understand '" + s + "'.")
    if info["kind"] == "month":
        start, end = full_month(info["year"] or ref_now.year, info["month"])
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": False}
    if info["kind"] == "date":
        start = make_dt(info, info["year"] or ref_now.year, False)
        end = start.replace(hour=23, minute=59, second=59) if not info.get("had_time") else start.replace(hour=23, minute=59, second=59)
        return {"from": start.timestamp(), "to": end.timestamp(), "swapped": False}
    if info["kind"] == "day":
        raise PhraseError("A bare day number needs a month (e.g. '14 Dec' or 'Dec 1 to 5').")
    if info["kind"] == "time":
        raise PhraseError("A time alone needs a date (e.g. '14 Dec 22:00 to 06:00').")
    raise PhraseError("Couldn't understand '" + s + "'.")


def parse_explicit_dt(text, ref_now, end_of_day=False):
    """Parse a date/time typed at a prompt. Raises PhraseError with a readable message."""
    raw = (text or "").strip()
    if not raw:
        raise PhraseError("Date/time is empty.")
    try:
        epoch = graph.parse_local_datetime(raw, end_of_day=end_of_day)
        return dt.datetime.fromtimestamp(epoch).astimezone()
    except ValueError:
        pass
    info = parse_side_info(raw)
    if info and info["kind"] == "date":
        return make_dt(info, info["year"] or ref_now.year, end_of_day)
    raise PhraseError(DATE_HELP)


def _explicit_has_time(text):
    raw = (text or "").strip()
    if not raw:
        return False
    try:
        info = parse_side_info(raw)
    except PhraseError:
        info = None
    if info and info.get("kind") == "date":
        return bool(info.get("had_time"))
    # ISO datetime strings accepted by parse_local_datetime include a time.
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}[T ]", raw))


def swap_explicit_datetimes(start_dt, end_dt, start_text, end_text):
    """Swap reversed explicit endpoints while preserving date-only full-day bounds."""
    start_has_time = _explicit_has_time(start_text)
    end_has_time = _explicit_has_time(end_text)
    new_start = end_dt if end_has_time else end_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    new_end = start_dt if start_has_time else start_dt.replace(hour=23, minute=59, second=59, microsecond=0)
    return new_start, new_end


def describe_epoch(t):
    return graph.date_range_text(t, t).split(" – ")[0] if t is not None else "—"


# ---------- temporary files ----------
def prune_explore(verbose=True):
    removed = []
    if not os.path.isdir(EXPLORE_DIR):
        return removed
    now = time.time()
    try:
        names = sorted(os.listdir(EXPLORE_DIR))
    except OSError:
        return removed
    for name in names:
        if not (name.startswith(FILE_PREFIX) and name.endswith(".html")):
            continue
        path = os.path.join(EXPLORE_DIR, name)
        try:
            if os.path.isfile(path) and now - os.path.getmtime(path) >= PRUNE_AGE:
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    if verbose and removed:
        print(f"Pruned {len(removed)} temporary explore file{'s' if len(removed) != 1 else ''} older than 24h.")
    return removed


def temp_output_path(from_t, to_t, res_sec, explicit=None):
    if explicit:
        return os.path.expanduser(explicit)
    os.makedirs(EXPLORE_DIR, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    def day(t):
        return dt.datetime.fromtimestamp(t).strftime("%Y%m%d") if t is not None else "start"
    a = day(from_t)
    b = "latest" if to_t is None else day(to_t)
    spec = RES_SPEC_BY_SEC.get(res_sec, f"{res_sec}s")
    return os.path.join(EXPLORE_DIR, f"{FILE_PREFIX}{a}_to_{b}-{spec}-{stamp}.html")


def _run_desktop_opener(cmd):
    """Run a desktop opener (xdg-open/gio/open) and return (ok, error)."""
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12, text=True)
    except subprocess.TimeoutExpired:
        # An opener that stays alive is usually waiting on an already-running browser.
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, f"{Path(cmd[0]).name}: {exc}"
    if res.returncode == 0:
        # Some desktop openers (notably Flatpak browsers like Zen/Firefox) print
        # harmless sandbox warnings to stderr while opening the file successfully.
        # Exit status 0 is the success signal; stderr may contain unrelated noise.
        return True, None
    err = (res.stderr or "").strip()
    last_line = err.splitlines()[-1] if err else f"exit status {res.returncode}"
    return False, f"{Path(cmd[0]).name}: {last_line[:160]}"


def _launch_direct_browser(cmd):
    """Start a browser directly without blocking or killing it on timeout."""
    try:
        with tempfile.TemporaryFile() as errf:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errf,
                start_new_session=True,
            )
            try:
                rc = proc.wait(timeout=0.8)
            except subprocess.TimeoutExpired:
                # Chrome/Chromium can stay attached as the main browser process.
                # Still running after a short grace period means it launched.
                return True, None
            if rc == 0:
                return True, None
            errf.seek(0)
            err = errf.read().decode("utf-8", "replace").strip()
            last_line = err.splitlines()[-1] if err else f"exit status {rc}"
            return False, f"{Path(cmd[0]).name}: {last_line[:160]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{Path(cmd[0]).name}: {exc}"


def open_in_browser(path):
    """Open the file in the desktop browser without leaking child-process noise.

    Tries the desktop opener first (xdg-open / gio open), then known browsers
    directly (Chrome, Chromium, Firefox, Zen, Brave, Edge). Child stdout/stderr
    is captured so Flatpak/sandbox errors do not spill into the terminal; if
    every attempt fails, prints a friendly message and the path.
    """
    p = str(Path(path).resolve())
    errors = []
    if sys.platform == "darwin":
        candidates = [(["open", p], False)]
    elif os.name == "nt":
        try:
            os.startfile(p)  # type: ignore[attr-defined]
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"Could not open the browser ({exc}). Open this file: {p}")
            return False
    else:
        uri = Path(p).as_uri()
        candidates = []
        seen = set()
        for name, cmd in (("xdg-open", ["xdg-open", uri]), ("gio", ["gio", "open", uri])):
            exe = shutil.which(name)
            if exe:
                candidates.append(([exe] + cmd[1:], False))
                seen.add(os.path.realpath(exe))
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "firefox", "zen", "brave-browser", "microsoft-edge"):
            exe = shutil.which(name)
            if exe and os.path.realpath(exe) not in seen:
                seen.add(os.path.realpath(exe))
                # Chrome/Chromium-based flags: open a new window/tab and detach from this process
                extra = ["--new-window"] if name.startswith(("google-chrome", "chromium", "brave", "microsoft-edge")) else []
                candidates.append(([exe] + extra + [uri], True))
    for cmd, direct in candidates:
        ok, err = _launch_direct_browser(cmd) if direct else _run_desktop_opener(cmd)
        if ok:
            return True
        if err:
            errors.append(err)
    print("Could not open a browser automatically.")
    for e in errors[:3]:
        print("  -", e)
    print("Open this file manually:", p)
    return False


def print_kept_note(path):
    print("Kept for reading.")
    print("Delete when done: rm " + shlex.quote(str(path)))
    try:
        inside_cache = os.path.dirname(os.path.abspath(str(path))) == os.path.abspath(EXPLORE_DIR)
    except Exception:
        inside_cache = False
    if inside_cache:
        print("It is also auto-pruned on the next `battery-explore` run after 24 hours.")
    else:
        print("This file is outside the explore cache; remove it manually when done.")


# ---------- interactive flow ----------
def interactive(args):
    ref_now = dt.datetime.now().astimezone()
    summary = scan_csv(DEFAULT_CSV)
    print("Battery history:", summary["path"])
    if not summary["exists"] or summary["rows"] == 0:
        print("  No samples found in the CSV yet. Let the logger run for a minute, then try again.")
        return 1
    range_text = graph.date_range_text(summary["first_t"], summary["last_t"])
    print(f"  {range_text} · {summary['rows']:,} rows · {summary['size'] / 1024:.0f} KB")
    print("  Default battery.html embeds the last 60 days. This tool builds a temporary dashboard for any window.")
    print_examples()
    print()

    selected = None
    while True:
        print("What window do you want to explore?")
        print("  1) Last 24 hours")
        print("  2) Last 7 days")
        print("  3) Last 30 days")
        print("  4) Enter start and end dates")
        print("  5) Type a date phrase")
        print("  6) Entire history")
        print("  7) Quit")
        choice = ask("Choose [1-7] or type a phrase directly (h = examples, q = quit): ")
        low = choice.lower()
        if low in ("7", "q", "quit", "exit"):
            print("Bye.")
            return 0
        if low in ("h", "?", "help", "examples"):
            print_examples()
            print()
            continue
        parsed = None
        if low == "1":
            parsed = {"from": (ref_now - dt.timedelta(hours=24)).timestamp(), "to": ref_now.timestamp(), "swapped": False}
        elif low == "2":
            parsed = {"from": (ref_now - dt.timedelta(days=7)).timestamp(), "to": ref_now.timestamp(), "swapped": False}
        elif low == "3":
            parsed = {"from": (ref_now - dt.timedelta(days=30)).timestamp(), "to": ref_now.timestamp(), "swapped": False}
        elif low == "6":
            parsed = {"from": None, "to": None, "swapped": False}
        elif low == "4":
            while True:
                start_s = ask("Start (YYYY-MM-DD or YYYY-MM-DD HH:MM; e.g. 2026-11-20 or '20 Nov 2026 22:00'; q = quit): ")
                if start_s.lower() in ("q", "quit", "exit"):
                    print("Bye.")
                    return 0
                try:
                    start_dt = parse_explicit_dt(start_s, ref_now, end_of_day=False)
                    break
                except PhraseError as exc:
                    print("  Couldn't parse start:", exc)
            while True:
                end_s = ask("End (same formats; blank = same day 23:59): ")
                try:
                    if not end_s:
                        end_dt = start_dt.replace(hour=23, minute=59, second=59, microsecond=0)
                    else:
                        end_dt = parse_explicit_dt(end_s, ref_now, end_of_day=True)
                    break
                except PhraseError as exc:
                    print("  Couldn't parse end:", exc)
            if end_dt < start_dt:
                print("End was before start — swapping them.")
                start_dt, end_dt = swap_explicit_datetimes(start_dt, end_dt, start_s, end_s)
            parsed = {"from": start_dt.timestamp(), "to": end_dt.timestamp(), "swapped": False}
        elif low == "5":
            while True:
                phrase = ask("Phrase (e.g. 'Dec 1 to 5', 'overnight 14 Dec', 'last 2 weeks'; q = back): ")
                if phrase.lower() in ("q", "quit", "exit", "back"):
                    parsed = None
                    break
                try:
                    parsed = parse_phrase(phrase, ref_now)
                    break
                except HelpRequested:
                    print_examples()
                except PhraseError as exc:
                    print("  Couldn't understand that:", exc)
                    print_examples()
            if parsed is None:
                print()
                continue
            # confirm below
        else:
            # treat free text as a phrase
            try:
                parsed = parse_phrase(choice, ref_now)
            except HelpRequested:
                print_examples()
                continue
            except PhraseError as exc:
                print("  Couldn't understand that:", exc)
                print_examples()
                continue

        if parsed["from"] is None and parsed["to"] is None:
            show_from, show_to = summary["first_t"], summary["last_t"]
        else:
            show_from, show_to = parsed["from"], parsed["to"]
        if show_to is not None and show_from is not None and show_to < show_from:
            show_from, show_to = show_to, show_from
        if low in ("5",) or (low not in ("1", "2", "3", "4", "6", "7") and parsed is not None):
            print("Interpreted as: " + graph.date_range_text(show_from, show_to) + (" (swapped)" if parsed.get("swapped") else ""))
            if not ask_yes("Use this range?", True):
                print()
                continue
        # clip to data range
        clip_from = max(parsed["from"], summary["first_t"]) if parsed["from"] is not None else summary["first_t"]
        clip_to = min(parsed["to"], summary["last_t"]) if parsed["to"] is not None else summary["last_t"]
        if clip_from > clip_to:
            print(f"No samples in {graph.date_range_text(show_from, show_to)}. Data exists from {range_text}.")
            if not ask_yes("Choose another range?", True):
                return 0
            print()
            continue
        if parsed["from"] is not None and (abs(clip_from - parsed["from"]) > 60 or abs(clip_to - parsed["to"]) > 60):
            print("  Clipped to available samples: " + graph.date_range_text(clip_from, clip_to))
        selected = (clip_from, clip_to)
        print("Selected: " + graph.date_range_text(clip_from, clip_to))
        break

    from_t, to_t = selected
    in_range = scan_csv(DEFAULT_CSV, from_t, to_t)
    if in_range["rows"] == 0:
        print("No samples in that range.")
        return 1
    span = to_t - from_t
    auto_res = graph.resolution_seconds("auto", in_range["rows"], span)
    print()
    print("Resolution:")
    print("  auto = 1-minute up to ~90,000 rows, 5-minute for longer ranges, 15-minute for multi-year ranges.")
    print("  Choices: auto, 1m, 5m, 15m, 1h")
    while True:
        res_choice = ask("Resolution [auto]: ", "auto").lower()
        if res_choice not in ("auto", "1m", "5m", "15m", "1h"):
            print("  Invalid choice. Enter auto, 1m, 5m, 15m or 1h.")
            continue
        res_sec = auto_res if res_choice == "auto" else RES_SEC_BY_SPEC[res_choice]
        if res_sec == 60 and in_range["rows"] > 300000:
            print(f"  Warning: raw 1-minute embedding of {in_range['rows']:,} rows may produce a large file (~{95 + in_range['rows'] * 0.015:.0f} KB) and use more memory.")
            if not ask_yes("  Continue with 1m anyway?", False):
                continue
        break
    est_rows = in_range["rows"] if res_sec == 60 else min(in_range["rows"], max(1, int(span // res_sec) + 2))
    est_kb = 95 + est_rows * 0.015
    print(f"Preview: {graph.date_range_text(from_t, to_t)} · {in_range['rows']:,} raw rows → {est_rows:,} rows at {graph.format_res_label(res_sec)} resolution · estimated HTML ~{est_kb:.0f} KB")
    if not ask_yes("Generate temporary dashboard?", True):
        print("Cancelled.")
        return 0
    load_spec = RES_SPEC_BY_SEC[res_sec]
    rows, health, stats = graph.load_data(DEFAULT_CSV, from_t, to_t, load_spec)
    if not rows:
        print("No samples to embed in that range.")
        return 1
    stats["resolutionSec"] = res_sec
    actual_from, actual_to = rows[0][0], rows[-1][0]
    range_text = graph.date_range_text(actual_from, actual_to)
    res_label = graph.format_res_label(res_sec)
    host = graph.hostname()
    out_path = temp_output_path(actual_from, actual_to, res_sec, explicit=args.output)
    scope_note = f"Temporary exploration · {range_text} · {res_label} {'samples' if res_sec == 60 else 'buckets'}"
    meta = graph.build_meta(rows, stats, host=host, csv_path=DEFAULT_CSV, window_label=range_text,
                            scope_note=scope_note, temporary=True, label=range_text, from_t=from_t, to_t=to_t)
    size = graph.render_page(rows, health, meta, out_path)
    print(f"Wrote {out_path} ({len(rows):,} rows, {res_label} resolution, {size / 1024:.0f} KB)")
    if ask_yes("Open in browser now?", True):
        open_in_browser(out_path)
    if ask_yes("Delete this temporary file now? (choose n to keep it while you read)", False):
        try:
            os.remove(out_path)
            print("Deleted.")
        except OSError as exc:
            print("Could not delete:", exc)
    else:
        print_kept_note(out_path)
    return 0


# ---------- non-interactive flags ----------
def noninteractive(args, summary):
    ref_now = dt.datetime.now().astimezone()
    if args.phrase:
        try:
            parsed = parse_phrase(args.phrase, ref_now)
        except HelpRequested:
            print_examples()
            return 0
        except PhraseError as exc:
            print(str(exc), file=sys.stderr)
            print_examples_from_stderr()
            return 2
        from_t, to_t = parsed["from"], parsed["to"]
    else:
        try:
            from_dt = parse_explicit_dt(args.from_, ref_now, False) if args.from_ else None
            to_dt = parse_explicit_dt(args.to, ref_now, True) if args.to else None
        except PhraseError as exc:
            print("Invalid date/time:", exc, file=sys.stderr)
            print(DATE_HELP, file=sys.stderr)
            return 2
        if from_dt is not None and to_dt is not None and to_dt < from_dt:
            print("End was before start — swapping them.", file=sys.stderr)
            from_dt, to_dt = swap_explicit_datetimes(from_dt, to_dt, args.from_, args.to)
        from_t = from_dt.timestamp() if from_dt is not None else (summary["first_t"] if summary["rows"] else None)
        to_t = to_dt.timestamp() if to_dt is not None else (summary["last_t"] if summary["rows"] else None)
        if from_t is None or to_t is None:
            print("No samples in the CSV yet.", file=sys.stderr)
            return 1
    if summary["rows"] == 0:
        print("No samples in the CSV yet.", file=sys.stderr)
        return 1
    if from_t is None:
        from_t = summary["first_t"]
    if to_t is None:
        to_t = summary["last_t"]
    from_t = max(from_t, summary["first_t"])
    to_t = min(to_t, summary["last_t"])
    if from_t > to_t:
        print(f"No samples in that range. Data exists from {graph.date_range_text(summary['first_t'], summary['last_t'])}.", file=sys.stderr)
        return 1
    resolution = args.resolution if args.resolution in ("auto", "1m", "5m", "15m", "1h") else "auto"
    in_range = scan_csv(DEFAULT_CSV, from_t, to_t)
    if resolution == "auto":
        res_sec = graph.resolution_seconds("auto", in_range["rows"], to_t - from_t)
    else:
        res_sec = RES_SEC_BY_SPEC[resolution]
    load_spec = RES_SPEC_BY_SEC[res_sec]
    rows, health, stats = graph.load_data(DEFAULT_CSV, from_t, to_t, load_spec)
    if not rows:
        print("No samples in that range.", file=sys.stderr)
        return 1
    stats["resolutionSec"] = res_sec
    actual_from, actual_to = rows[0][0], rows[-1][0]
    range_text = graph.date_range_text(actual_from, actual_to)
    res_label = graph.format_res_label(res_sec)
    host = graph.hostname()
    out_path = temp_output_path(actual_from, actual_to, res_sec, explicit=args.output)
    scope_note = f"Temporary exploration · {range_text} · {res_label} {'samples' if res_sec == 60 else 'buckets'}"
    meta = graph.build_meta(rows, stats, host=host, csv_path=DEFAULT_CSV, window_label=range_text,
                            scope_note=scope_note, temporary=True, label=range_text, from_t=from_t, to_t=to_t)
    size = graph.render_page(rows, health, meta, out_path)
    print(f"Wrote {out_path} ({len(rows):,} rows, {res_label} resolution, {size / 1024:.0f} KB)")
    if args.open:
        open_in_browser(out_path)
    print_kept_note(out_path)
    return 0


def print_examples_from_stderr():
    print("Examples: " + " · ".join(EXAMPLES), file=sys.stderr)


def main(argv=None):
    global DEFAULT_CSV, EXPLORE_DIR
    parser = argparse.ArgumentParser(
        description="Build a temporary battery & thermal dashboard HTML for any historical date range.",
        epilog="Run without arguments for an interactive menu. Examples: " + " · ".join(EXAMPLES),
    )
    parser.add_argument("--from", dest="from_", default=None, help="window start (YYYY-MM-DD or YYYY-MM-DD HH:MM, or '14 Dec 2026')")
    parser.add_argument("--to", default=None, help="window end (same formats; date-only ends at 23:59:59)")
    parser.add_argument("--phrase", default=None, help="describe the window in words, e.g. 'last 2 weeks', 'Nov', 'overnight 14 Dec'")
    parser.add_argument("--resolution", default="auto", help="auto, 1m, 5m, 15m or 1h (default: auto)")
    parser.add_argument("--output", default=None, help="write the temporary HTML to this path instead of ~/.cache/battery-thermal-log/explore/")
    parser.add_argument("--open", action="store_true", help="open the generated file in the default browser")
    parser.add_argument("--no-prune", action="store_true", help="skip pruning old temporary explore files at startup")
    parser.add_argument("--data-dir", default=None, help="override the data directory")
    parser.add_argument("--cache-dir", default=None, help="override the cache directory (explore files go in <cache-dir>/explore)")
    parser.add_argument("--config", default=None, help="path to config.json")
    parser.add_argument("--csv", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.resolution not in ("auto", "1m", "5m", "15m", "1h"):
        parser.error("--resolution must be one of: auto, 1m, 5m, 15m, 1h")
    try:
        cfg = paths.load_config(args.config)
    except Exception:
        cfg = dict(paths.DEFAULT_CONFIG)
    if args.csv:
        DEFAULT_CSV = os.path.expanduser(args.csv)
    else:
        DEFAULT_CSV = str(paths.resolve_data_dir(args.data_dir, cfg) / "samples.csv")
    cache_dir = Path(os.path.expanduser(args.cache_dir)) if args.cache_dir else Path(os.path.expanduser(str(cfg.get("cache_dir") or paths.default_cache_dir())))
    EXPLORE_DIR = str(cache_dir / "explore")
    try:
        if not args.no_prune:
            prune_explore(verbose=True)
        summary = scan_csv(DEFAULT_CSV)
        noninteractive_mode = bool(args.from_ or args.to or args.phrase)
        if noninteractive_mode:
            return noninteractive(args, summary)
        return interactive(args)
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
