"""Dashboard generator: self-contained, offline HTML snapshot with Canvas charts.

Embeds a rolling window (default: last 60 days) compressed with gzip + base64;
the browser inflates it with DecompressionStream. Also used by battery-explore
to render temporary dashboards for arbitrary historical ranges.
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import gzip
import html
import json
import os
import re
import socket
import time
from pathlib import Path

from . import paths, schema

BASE = paths.default_data_dir()
CSVP = str(Path(BASE) / "samples.csv")
OUT = str(Path(BASE) / "battery.html")
RESOLUTION_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}
AUTO_MAX_ROWS = 90000
DEFAULT_DAYS = 60
_TEMPLATE = None


def load_template():
    global _TEMPLATE
    if _TEMPLATE is None:
        path = Path(__file__).resolve().parent / "templates" / "dashboard.html"
        _TEMPLATE = path.read_text(encoding="utf-8")
    return _TEMPLATE


def hostname():
    return paths.hostname()


def fnum(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def rnd(value, digits):
    return None if value is None else round(value, digits)


def row_from_csv(r):
    """Return one compact row from a CSV DictReader row, or None if epoch is bad.

    Row layout:
    [epoch, soc, volts, watts, ac, state, energy_wh, full_wh,
     cpu, gpu, nvme_hottest, pch, wifi, nvme_1, nvme_2, nvme_3,
     fan1_rpm, fan2_rpm, event]
    """
    def get(key):
        v = r.get(key)
        return v if v is not None else schema.canonical_get(r, key)

    t = fnum(get("epoch"))
    if t is None:
        return None
    soc = fnum(get("soc"))
    volts = fnum(get("volts"))
    watts = fnum(get("watts"))
    ac_raw = (get("ac") or "").strip()
    ac = 1 if ac_raw == "1" else 0
    state = (get("state") or "").strip().lower()
    energy = fnum(get("energy_wh"))
    full = fnum(get("full_wh"))
    cpu = fnum(get("cpu_c"))
    gpu = fnum(get("gpu_c"))
    pch = fnum(get("pch_c"))
    wifi = fnum(get("wifi_c"))
    n1 = fnum(get("nvme_1_c"))
    n2 = fnum(get("nvme_2_c"))
    n3 = fnum(get("nvme_3_c"))
    nv = [v for v in (n1, n2, n3) if v is not None]
    fan1 = fnum(get("fan1_rpm"))
    fan2 = fnum(get("fan2_rpm"))
    event = (get("event") or "").strip()
    return [
        int(round(t)),
        None if soc is None else int(round(soc)),
        rnd(volts, 3),
        rnd(watts, 2),
        ac,
        state,
        rnd(energy, 3),
        rnd(full, 3),
        rnd(cpu, 1),
        rnd(gpu, 1),
        rnd(max(nv), 1) if nv else None,
        rnd(pch, 1),
        rnd(wifi, 1),
        rnd(n1, 1),
        rnd(n2, 1),
        rnd(n3, 1),
        None if fan1 is None else round(fan1),
        None if fan2 is None else round(fan2),
        event,
    ]


def parse_local_datetime(text, end_of_day=False):
    """Parse 'YYYY-MM-DD' or 'YYYY-MM-DD[T ]HH:MM[:SS]' as local time -> epoch seconds.

    Raises ValueError with a readable message on bad input.
    """
    s = (text or "").strip()
    if not s:
        raise ValueError("empty date/time")
    date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s))
    norm = s.replace(" ", "T")
    try:
        if date_only:
            d = dt.datetime.strptime(norm, "%Y-%m-%d")
        else:
            d = dt.datetime.fromisoformat(norm)
    except ValueError:
        raise ValueError("use YYYY-MM-DD or YYYY-MM-DD HH:MM")
    if d.tzinfo is None:
        d = d.astimezone()
    if date_only and end_of_day:
        d = d + dt.timedelta(days=1) - dt.timedelta(seconds=1)
    return d.timestamp()


def resolution_seconds(spec, row_count, span_sec):
    if spec in RESOLUTION_SECONDS:
        return RESOLUTION_SECONDS[spec]
    if row_count <= 0:
        return 60
    if row_count <= AUTO_MAX_ROWS:
        return 60
    for res in (300, 900, 3600):
        if span_sec <= 0 or (span_sec / res) <= AUTO_MAX_ROWS:
            return res
    return 3600


def format_res_label(res_sec):
    return {60: "1-minute", 300: "5-minute", 900: "15-minute", 3600: "1-hour"}.get(res_sec, f"{res_sec}-second")


def aggregate_rows(rows, res_sec):
    """Aggregate 1-minute rows into fixed buckets.

    Averages: charge, volts, watts, energy, fans. Maximum: temperatures (so thermal
    peaks are preserved). Last value: full capacity. Majority: AC, state.
    """
    if res_sec <= 60 or not rows:
        return rows
    buckets = {}
    for r in rows:
        buckets.setdefault(int(r[0] // res_sec), []).append(r)
    out = []
    for key in sorted(buckets):
        g = buckets[key]
        n = len(g)

        def avg_idx(i):
            vals = [x[i] for x in g if x[i] is not None]
            return (sum(vals) / len(vals)) if vals else None

        def max_idx(i):
            vals = [x[i] for x in g if x[i] is not None]
            return max(vals) if vals else None

        states = {}
        for x in g:
            st = x[5] or ""
            states[st] = states.get(st, 0) + 1
        state = max(states, key=lambda k: (states[k], k)) if states else ""
        ac = 1 if sum(1 for x in g if x[4]) * 2 > n else 0
        last_fu = next((x[7] for x in reversed(g) if x[7] is not None), None)
        events = sorted(set(x[18] for x in g if x[18]))
        s_avg = avg_idx(1)
        fan1 = avg_idx(16)
        fan2 = avg_idx(17)
        out.append([
            int(round(sum(x[0] for x in g) / n)),
            rnd(s_avg, 1) if s_avg is not None else None,
            rnd(avg_idx(2), 3),
            rnd(avg_idx(3), 2),
            ac,
            state,
            rnd(avg_idx(6), 3),
            None if last_fu is None else rnd(last_fu, 3),
            rnd(max_idx(8), 1),
            rnd(max_idx(9), 1),
            rnd(max_idx(10), 1),
            rnd(max_idx(11), 1),
            rnd(max_idx(12), 1),
            rnd(max_idx(13), 1),
            rnd(max_idx(14), 1),
            rnd(max_idx(15), 1),
            None if fan1 is None else round(fan1),
            None if fan2 is None else round(fan2),
            ";".join(events),
        ])
    return out


def _build_bucket_row(b, res_sec):
    n = b["n"]

    def avg(sum_key, cnt_key=None):
        c = b["cnt"][sum_key]
        return (b["sum"][sum_key] / c) if c else None

    def mx(i):
        return b["max"].get(i)

    state = max(b["states"], key=lambda k: (b["states"][k], k)) if b["states"] else ""
    s_avg = avg(1)
    fan1, fan2 = avg(16), avg(17)
    fu = b["fu"]
    return [
        int(round(b["t_sum"] / n)),
        rnd(s_avg, 1) if s_avg is not None else None,
        rnd(avg(2), 3),
        rnd(avg(3), 2),
        1 if b["ac"] * 2 > n else 0,
        state,
        rnd(avg(6), 3),
        None if fu is None else rnd(fu, 3),
        rnd(mx(8), 1),
        rnd(mx(9), 1),
        rnd(mx(10), 1),
        rnd(mx(11), 1),
        rnd(mx(12), 1),
        rnd(mx(13), 1),
        rnd(mx(14), 1),
        rnd(mx(15), 1),
        None if fan1 is None else round(fan1),
        None if fan2 is None else round(fan2),
        ";".join(sorted(b["ev"])),
    ]


AVG_IDX = (1, 2, 3, 6, 16, 17)
MAX_IDX = (8, 9, 10, 11, 12, 13, 14, 15)


def _new_bucket():
    return {"n": 0, "t_sum": 0, "sum": {i: 0.0 for i in AVG_IDX}, "cnt": {i: 0 for i in AVG_IDX},
            "max": {}, "ac": 0, "states": {}, "fu": None, "ev": set()}


def _add_to_bucket(b, row):
    b["n"] += 1
    b["t_sum"] += row[0]
    for i in AVG_IDX:
        v = row[i]
        if v is not None:
            b["sum"][i] += v
            b["cnt"][i] += 1
    for i in MAX_IDX:
        v = row[i]
        if v is not None and (i not in b["max"] or v > b["max"][i]):
            b["max"][i] = v
    if row[4]:
        b["ac"] += 1
    st = row[5] or ""
    b["states"][st] = b["states"].get(st, 0) + 1
    if row[7] is not None:
        b["fu"] = row[7]
    if row[18]:
        b["ev"].add(row[18])


def load_data(csv_path, from_t=None, to_t=None, resolution="auto"):
    """Stream the full CSV, keeping rows in [from_t, to_t] and all-time health transitions.

    For explicit coarse resolutions (5m/15m/1h) buckets are accumulated while
    streaming, so memory stays small even for multi-year ranges.
    """
    selected = []
    buckets = {}
    stream_coarse = resolution in ("5m", "15m", "1h")
    explicit_res = RESOLUTION_SECONDS.get(resolution) if resolution in RESOLUTION_SECONDS else None
    total = 0
    selected_count = 0
    first_t = None
    last_t = None
    health_points = []
    health_first = None
    health_last = None
    last_fu = None
    if os.path.exists(csv_path):
        with open(csv_path, newline="") as f:
            for r in csv.DictReader(f):
                row = row_from_csv(r)
                if row is None:
                    continue
                total += 1
                fu = row[7]
                if fu is not None:
                    if health_first is None:
                        health_first = row[0]
                    health_last = row[0]
                    if last_fu is None or abs(fu - last_fu) > 0.0005:
                        health_points.append([row[0], fu])
                        last_fu = fu
                if from_t is not None and row[0] < from_t:
                    continue
                if to_t is not None and row[0] > to_t:
                    continue
                selected_count += 1
                if first_t is None or row[0] < first_t:
                    first_t = row[0]
                if last_t is None or row[0] > last_t:
                    last_t = row[0]
                if stream_coarse:
                    key = int(row[0] // explicit_res)
                    b = buckets.get(key)
                    if b is None:
                        b = _new_bucket()
                        buckets[key] = b
                    _add_to_bucket(b, row)
                else:
                    selected.append(row)
    if stream_coarse:
        rows = [_build_bucket_row(buckets[k], explicit_res) for k in sorted(buckets)]
        raw_count = selected_count
        res_sec = explicit_res
    else:
        out_of_order = any(selected[i][0] < selected[i - 1][0] for i in range(1, len(selected)))
        if out_of_order:
            selected.sort(key=lambda x: x[0])
        raw_count = len(selected)
        span = (selected[-1][0] - selected[0][0]) if raw_count >= 2 else 0
        res_sec = resolution_seconds(resolution, raw_count, span)
        rows = selected if res_sec <= 60 else aggregate_rows(selected, res_sec)
    health = None
    if health_first is not None:
        health = {"firstT": health_first, "lastT": health_last, "points": health_points}
    stats = {
        "totalRows": total,
        "rawRows": raw_count,
        "rows": len(rows),
        "resolutionSec": res_sec,
        "resolution": resolution,
        "firstT": first_t,
        "lastT": last_t,
    }
    return rows, health, stats


def encode_rows(rows):
    data_json = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    gz = gzip.compress(data_json.encode("utf-8"), compresslevel=9, mtime=0)
    return base64.b64encode(gz).decode("ascii")


def date_range_text(t0, t1):
    d0 = dt.datetime.fromtimestamp(t0).astimezone()
    d1 = dt.datetime.fromtimestamp(t1).astimezone()
    if d0.date() == d1.date():
        return d0.strftime("%d %b %Y, %H:%M") + " – " + d1.strftime("%H:%M")
    return d0.strftime("%d %b %Y, %H:%M") + " – " + d1.strftime("%d %b %Y, %H:%M")


def render_page(rows, health, meta, out_path):
    now = dt.datetime.now().astimezone()
    host = meta.get("host") or hostname()
    meta_js = {
        "rows": len(rows),
        "rawRows": meta.get("rawRows", len(rows)),
        "totalRows": meta.get("totalRows", meta.get("rawRows", len(rows))),
        "resolutionSec": meta.get("resolutionSec", 60),
        "from": meta.get("from"),
        "to": meta.get("to"),
        "temporary": bool(meta.get("temporary")),
        "label": meta.get("label") or "",
        "host": host,
    }
    meta_json = json.dumps(meta_js, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    health_json = json.dumps(health, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    data_b64 = encode_rows(rows)
    page = (load_template()
            .replace("__PAGE_TITLE__", html.escape(meta.get("page_title") or f"Battery & Thermal Log — {host}"))
            .replace("__HOST__", html.escape(host))
            .replace("__UPDATED__", html.escape(now.strftime("%H:%M:%S %Z")))
            .replace("__SCOPE_NOTE__", html.escape(meta.get("scope_note") or ""))
            .replace("__WINDOW_NOTE__", meta.get("window_note") or "")
            .replace("__GENERATED__", html.escape(now.isoformat(timespec="seconds")))
            .replace("__META__", meta_json)
            .replace("__HEALTH__", health_json)
            .replace("__DATA_B64__", data_b64))
    tmp = out_path + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(tmp, "w") as f:
        f.write(page)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out_path)
    return len(page.encode("utf-8"))


def build_meta(rows, stats, *, host, csv_path, window_label, scope_note, temporary=False, label=None, from_t=None, to_t=None):
    host = host or hostname()
    res_label = format_res_label(stats["resolutionSec"])
    if rows:
        t0, t1 = rows[0][0], rows[-1][0]
    else:
        t0, t1 = from_t, to_t
    if t0 is not None and t1 is not None:
        range_text = date_range_text(t0, t1)
    else:
        range_text = "no samples"
    count = len(rows)
    unit = "sample" if stats["resolutionSec"] == 60 else "bucket"
    if temporary:
        lbl = label or window_label or range_text
        page_title = f"Battery exploration · {lbl} — {host}"
        scope = scope_note or (lbl + " · " + res_label + " data")
        window_note = (f"Temporary exploration · {html.escape(range_text)} · {count:,} {unit}{'' if count == 1 else 's'} at "
                       f"{res_label} resolution · source <code>{html.escape(csv_path)}</code> · delete this file when done")
    else:
        lbl = label or window_label or range_text
        page_title = f"Battery & Thermal Log — {host}"
        scope = scope_note or (lbl + " · " + res_label + " data")
        window_note = (f"Embedded window: {html.escape(lbl.lower())} ({html.escape(range_text)}) · {count:,} {unit}{'' if count == 1 else 's'} at "
                       f"{res_label} resolution · full history: <code>{html.escape(csv_path)}</code> · older periods: <code>battery-explore</code>")
    return {
        "host": host,
        "page_title": page_title,
        "scope_note": scope,
        "window_note": window_note,
        "label": lbl,
        "temporary": temporary,
        "from": t0,
        "to": t1,
        "rawRows": stats["rawRows"],
        "rows": count,
        "totalRows": stats["totalRows"],
        "resolutionSec": stats["resolutionSec"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Render the battery & thermal dashboard HTML snapshot.")
    parser.add_argument("--csv", default=None, help="source CSV (default: samples.csv in the data directory)")
    parser.add_argument("--output", default=None, help="output HTML path (default: battery.html in the data directory)")
    parser.add_argument("--data-dir", default=None, help="override the data directory")
    parser.add_argument("--config", default=None, help="path to config.json")
    parser.add_argument("--host", default=None, help="display name shown in the page header")
    parser.add_argument("--days", type=float, default=None, help="embed the last N days (default: dashboard_days from config, normally 60)")
    parser.add_argument("--from", dest="from_", default=None, help="explicit window start (YYYY-MM-DD or YYYY-MM-DD HH:MM)")
    parser.add_argument("--to", default=None, help="explicit window end (YYYY-MM-DD or YYYY-MM-DD HH:MM)")
    parser.add_argument("--resolution", default="auto", choices=["auto", "1m", "5m", "15m", "1h"], help="data resolution (default: auto)")
    parser.add_argument("--label", default=None, help="optional label shown in the page header/footer")
    parser.add_argument("--temporary", action="store_true", help="mark the generated page as a temporary exploration file")
    args = parser.parse_args(argv)

    try:
        cfg = paths.load_config(args.config)
    except Exception:
        cfg = dict(paths.DEFAULT_CONFIG)
    data_dir = paths.resolve_data_dir(args.data_dir, cfg)
    csv_path = str(Path(os.path.expanduser(args.csv))) if args.csv else str(data_dir / "samples.csv")
    out_path = str(Path(os.path.expanduser(args.output))) if args.output else str(data_dir / "battery.html")
    host = args.host or hostname()

    now = dt.datetime.now().astimezone()
    from_t = to_t = None
    if args.from_ or args.to:
        if not args.from_ or not args.to:
            parser.error("--from and --to must be used together")
        try:
            from_t = parse_local_datetime(args.from_)
            to_t = parse_local_datetime(args.to, end_of_day=True)
        except ValueError as exc:
            parser.error(str(exc))
        if to_t <= from_t:
            parser.error("--to must be after --from")
        window_label = args.label or "Selected window"
        scope_note = args.label
    else:
        default_days = float(cfg.get("dashboard_days") or DEFAULT_DAYS)
        days = default_days if args.days is None else args.days
        if days <= 0:
            parser.error("--days must be positive")
        # Small +1s tolerance so a row written in the current second is included.
        to_t = now.timestamp() + 1.0
        from_t = to_t - days * 86400
        window_label = args.label or (f"Last {days:g} days" if days != int(days) else f"Last {int(days)} days")
        scope_note = args.label

    rows, health, stats = load_data(csv_path, from_t, to_t, args.resolution)
    meta = build_meta(rows, stats, host=host, csv_path=csv_path, window_label=window_label,
                      scope_note=scope_note, temporary=args.temporary, label=args.label,
                      from_t=from_t, to_t=to_t)
    size = render_page(rows, health, meta, out_path)
    print("wrote", out_path, f"({len(rows):,} rows, {format_res_label(stats['resolutionSec'])} data, {size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
