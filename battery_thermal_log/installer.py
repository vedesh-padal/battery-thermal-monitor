"""Scan → plan → confirm → apply installer, uninstaller and status helpers.

Everything the installer can change is listed in a plan before anything is
written. ``--dry-run`` prints the plan without touching the system, and files
that would be overwritten are backed up under ``<install_dir>/backups/``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__, paths, schema
from .providers import create_provider

APP_NAME = paths.APP_NAME
WRAPPER_MARKER = "# battery-thermal-log wrapper"
MANAGED_MARKER = "# Managed by battery-thermal-log"
WRAPPER_MODULES = {
    "battery-log": "battery_thermal_log.logger",
    "battery-graph": "battery_thermal_log.dashboard",
    "battery-explore": "battery_thermal_log.explore",
    "battery-thermal-log": "battery_thermal_log.cli",
}
SCHEDULERS = ("auto", "systemd", "cron", "launchd", "schtasks", "none")
TASK_LOGGER = r"BatteryThermalLog\Logger"
TASK_DASHBOARD = r"BatteryThermalLog\Dashboard"
LAUNCHD_LABELS = {
    "battery-log": "com.battery-thermal-log.logger",
    "battery-graph": "com.battery-thermal-log.graph",
}
CRON_BLOCK_RE = re.compile(r"# >>> battery-thermal-log >>>.*?# <<< battery-thermal-log <<<\n?", re.S)


class InstallerError(Exception):
    pass


# ---------- small helpers ----------
def _which(name):
    return shutil.which(name)


def _host():
    return paths.hostname()


def _opt(opts, key, default=None):
    if isinstance(opts, dict):
        return opts.get(key, default)
    return getattr(opts, key, default)


def _run_capture(cmd, run=None, timeout=20, input_text=None):
    run = run or subprocess.run
    return run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)


def _systemd_user_available(which, run):
    if not which("systemctl"):
        return False
    try:
        res = _run_capture(["systemctl", "--user", "is-system-running"], run=run, timeout=5)
    except Exception:
        return False
    out = (res.stdout or "").strip()
    return res.returncode == 0 or out in ("running", "degraded", "starting", "initializing", "maintenance")


def detect_scheduler(requested="auto", platform=None, which=None, run=None):
    """Return (scheduler_name, reason)."""
    which = which or _which
    run = run or subprocess.run
    plat = platform or paths.platform_name()
    requested = requested or "auto"
    if requested == "none":
        return "none", "scheduler installation skipped"
    if requested not in SCHEDULERS:
        raise InstallerError("Unknown scheduler %r" % requested)
    if requested != "auto":
        if requested == "systemd" and not which("systemctl"):
            return "systemd", "selected explicitly — warning: systemctl not found"
        if requested == "cron" and not which("crontab"):
            return "cron", "selected explicitly — warning: crontab not found"
        if requested == "launchd" and plat != "macos":
            return "launchd", "selected explicitly — warning: launchd is macOS-only"
        if requested == "schtasks" and plat != "windows":
            return "schtasks", "selected explicitly — warning: Task Scheduler is Windows-only"
        return requested, "selected explicitly"
    if plat == "linux":
        if _systemd_user_available(which, run):
            return "systemd", "systemd --user is available"
        if which("crontab"):
            return "cron", "systemd --user is not available; using crontab fallback"
        return "none", "no systemd --user and no crontab found"
    if plat == "macos":
        if which("launchctl"):
            return "launchd", "launchd user LaunchAgent"
        return "none", "launchctl not found"
    if plat == "windows":
        if which("schtasks"):
            return "schtasks", "Windows Task Scheduler"
        return "none", "schtasks not found"
    return "none", "no supported scheduler on %s" % plat


def write_text_atomic(path, content, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    if mode is not None and os.name != "nt":
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def wrapper_content(module, app_dir, config_file):
    app_dir = str(Path(app_dir).resolve())
    config_file = str(Path(config_file).resolve())
    return (
        "#!/usr/bin/env python3\n"
        + WRAPPER_MARKER + "\n"
        + "import os, sys\n"
        + "os.environ.setdefault('BTL_CONFIG_FILE', %r)\n" % config_file
        + "sys.path.insert(0, %r)\n" % app_dir
        + "from %s import main\n" % module
        + "if __name__ == '__main__':\n"
        + "    raise SystemExit(main())\n"
    )


def wrapper_is_managed(path):
    text = _read_text(path)
    return bool(text and WRAPPER_MARKER in text)


def _cmd_display(cmd):
    if isinstance(cmd, (list, tuple)):
        return " ".join(shlex.quote(str(x)) for x in cmd)
    return str(cmd)


def _python_exe_for_task(platform=None):
    exe = sys.executable or "python"
    if (platform or paths.platform_name()) == "windows":
        candidate = Path(exe).with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return exe


def task_command(wrapper_path, platform=None):
    if (platform or paths.platform_name()) == "windows":
        return [_python_exe_for_task(platform), str(wrapper_path)]
    return [str(wrapper_path)]


def _systemd_quote(path):
    text = str(path).replace("%", "%%")
    if re.search(r"\s", text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def _systemd_units_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(os.path.expanduser(base)) / "systemd" / "user"


def _launch_agents_dir():
    return Path(os.path.expanduser("~")) / "Library" / "LaunchAgents"


def csv_summary(path):
    path = Path(path)
    info = {"path": str(path), "exists": path.exists(), "rows": 0, "size": 0, "status": "missing", "first_iso": "", "last_iso": ""}
    if not path.exists():
        return info
    try:
        info["size"] = path.stat().st_size
    except OSError:
        pass
    info["status"] = schema.inspect_header(str(path))
    info["rows"] = schema.csv_row_count(str(path))
    try:
        with open(path, newline="") as f:
            first = f.readline()
            header = first
            if header:
                import csv as _csv
                try:
                    cols = next(_csv.reader([header]))
                    iso_idx = cols.index("iso") if "iso" in cols else 1
                except Exception:
                    iso_idx = 1
                line = f.readline()
                while line:
                    parts = line.rstrip("\n").split(",")
                    if len(parts) > iso_idx:
                        info["first_iso"] = parts[iso_idx]
                        break
                    line = f.readline()
        # last line: scan tail bytes without reading an arbitrarily large file
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = 4096
            data = b""
            pos = max(0, size - block)
            f.seek(pos)
            data = f.read()
            while data.count(b"\n") < 2 and pos > 0:
                block *= 2
                pos = max(0, size - block)
                f.seek(pos)
                data = f.read()
            lines = [ln for ln in data.splitlines() if ln.strip()]
            if lines:
                last = lines[-1].decode("utf-8", "ignore").split(",")
                if len(last) > iso_idx:
                    info["last_iso"] = last[iso_idx]
    except OSError:
        pass
    return info


def legacy_data_dir_with_csv():
    for d in paths.legacy_data_dirs():
        if (d / "samples.csv").exists():
            return d
    return None


# ---------- scheduler previews ----------
def systemd_preview(bin_dir, platform=None, which=None, run=None):
    units_dir = _systemd_units_dir()
    log_service = (
        MANAGED_MARKER + "\n"
        "[Unit]\nDescription=Append one battery/thermal sample to the local log\n\n"
        "[Service]\nType=oneshot\nExecStart=%s\nNice=10\n" % _systemd_quote(Path(bin_dir) / "battery-log")
    )
    log_timer = (
        MANAGED_MARKER + "\n"
        "[Unit]\nDescription=Sample battery and component temperatures once a minute\n\n"
        "[Timer]\nOnCalendar=*-*-* *:*:00\nAccuracySec=1s\nPersistent=true\nUnit=battery-log.service\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    graph_service = (
        MANAGED_MARKER + "\n"
        "[Unit]\nDescription=Render the battery & thermal dashboard HTML snapshot\n\n"
        "[Service]\nType=oneshot\nExecStart=%s\nNice=10\n" % _systemd_quote(Path(bin_dir) / "battery-graph")
    )
    graph_timer = (
        MANAGED_MARKER + "\n"
        "[Unit]\nDescription=Refresh the battery & thermal dashboard every minute\n\n"
        "[Timer]\nOnCalendar=*-*-* *:*:05\nAccuracySec=1s\nPersistent=true\nUnit=battery-graph.service\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    files = [
        (units_dir / "battery-log.service", log_service, "systemd logger service"),
        (units_dir / "battery-log.timer", log_timer, "systemd logger timer (every minute at :00)"),
        (units_dir / "battery-graph.service", graph_service, "systemd dashboard service"),
        (units_dir / "battery-graph.timer", graph_timer, "systemd dashboard timer (every minute at :05)"),
    ]
    existing_files = {str(p): _read_text(p) for p, _, _ in files if Path(p).exists()}
    pre = []
    timer_active = False
    if existing_files:
        pre.append({"cmd": ["systemctl", "--user", "stop", "battery-log.timer", "battery-graph.timer"], "ignore_failure": True,
                    "label": "Stop existing battery timers before rewriting units/migrating data"})
    post = [
        {"cmd": ["systemctl", "--user", "daemon-reload"], "ignore_failure": False, "label": "Reload systemd user units"},
        {"cmd": ["systemctl", "--user", "enable", "battery-log.timer", "battery-graph.timer"], "ignore_failure": False, "label": "Enable battery timers"},
        {"cmd": ["systemctl", "--user", "restart", "battery-log.timer", "battery-graph.timer"], "ignore_failure": False, "label": "Start/restart battery timers"},
    ]
    preview = [{"type": "write_file", "path": str(p), "content": c, "description": d} for p, c, d in files]
    return {
        "name": "systemd",
        "files": preview,
        "existing_files": existing_files,
        "pre_commands": pre,
        "post_commands": post,
        "commands_preview": [c["cmd"] for c in pre + post],
        "notes": ["Units are written to %s; existing battery-log/battery-graph units are replaced (old files backed up)." % units_dir],
    }


def _cron_block(bin_dir, platform=None):
    log_cmd = shlex.quote(str(Path(bin_dir) / "battery-log")).replace("%", r"\%")
    graph_cmd = shlex.quote(str(Path(bin_dir) / "battery-graph")).replace("%", r"\%")
    return (
        "# >>> battery-thermal-log >>>\n"
        "* * * * * %s >/dev/null 2>&1\n"
        "* * * * * sleep 5; %s >/dev/null 2>&1\n"
        "# <<< battery-thermal-log <<<\n" % (log_cmd, graph_cmd)
    )


def merge_crontab(existing, block):
    existing = existing or ""
    cleaned = CRON_BLOCK_RE.sub("", existing).rstrip("\n")
    return (cleaned + "\n\n" if cleaned else "") + block


def cron_preview(bin_dir, platform=None, which=None, run=None):
    which = which or _which
    run = run or subprocess.run
    existing_text = ""
    has_crontab = bool(which("crontab"))
    if has_crontab:
        try:
            res = _run_capture(["crontab", "-l"], run=run, timeout=8)
            if res.returncode == 0:
                existing_text = res.stdout or ""
        except Exception:
            existing_text = ""
    block = _cron_block(bin_dir, platform)
    has_old_block = bool(CRON_BLOCK_RE.search(existing_text))
    return {
        "name": "cron",
        "block": block,
        "existing_crontab": existing_text,
        "existing_block": has_old_block,
        "available": has_crontab,
        "pre_commands": [],
        "post_commands": [],
        "commands_preview": ["crontab - (install marked block)"],
        "notes": [
            "Existing crontab lines are preserved; only the marked battery-thermal-log block is added/replaced.",
            "The dashboard entry sleeps 5 seconds so it reads the sample written at :00.",
        ],
    }


def _plist_xml(label, program_args, interval=60):
    import plistlib
    data = {
        "Label": label,
        "ProgramArguments": [str(a) for a in program_args],
        "StartInterval": interval,
        "RunAtLoad": True,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_XML).decode("utf-8")


def launchd_preview(bin_dir, platform=None, which=None, run=None):
    agents = _launch_agents_dir()
    files = []
    for name in ("battery-log", "battery-graph"):
        label = LAUNCHD_LABELS[name]
        path = agents / (label + ".plist")
        content = _plist_xml(label, task_command(Path(bin_dir) / name, platform), interval=60)
        files.append((path, content, "launchd user agent for %s (every 60 seconds)" % name))
    existing_files = {str(p): _read_text(p) for p, _, _ in files if Path(p).exists()}
    uid = os.getuid() if hasattr(os, "getuid") else 501
    pre = []
    for p, _, _ in files:
        if str(p) in existing_files:
            pre.append({"cmd": ["launchctl", "bootout", "gui/%s" % uid, str(p)], "ignore_failure": True, "label": "Unload existing %s" % p.name})
    post = [{"cmd": ["launchctl", "bootstrap", "gui/%s" % uid, str(p)], "ignore_failure": False, "label": "Load %s" % p.name} for p, _, _ in files]
    preview = [{"type": "write_file", "path": str(p), "content": c, "description": d} for p, c, d in files]
    return {
        "name": "launchd",
        "files": preview,
        "existing_files": existing_files,
        "pre_commands": pre,
        "post_commands": post,
        "commands_preview": [c["cmd"] for c in pre + post],
        "notes": ["LaunchAgents are written to %s and loaded into gui/%s." % (agents, uid)],
    }


def schtasks_create_commands(bin_dir, platform=None):
    exe = _python_exe_for_task(platform)
    def tr(name):
        args = [exe, str(Path(bin_dir) / name)]
        return subprocess.list2cmdline(args)
    return [
        {"cmd": ["schtasks", "/Create", "/SC", "MINUTE", "/MO", "1", "/F", "/TN", TASK_LOGGER, "/TR", tr("battery-log")],
         "ignore_failure": False, "label": "Register logger task (every 1 minute)"},
        {"cmd": ["schtasks", "/Create", "/SC", "MINUTE", "/MO", "1", "/F", "/TN", TASK_DASHBOARD, "/TR", tr("battery-graph")],
         "ignore_failure": False, "label": "Register dashboard task (every 1 minute)"},
    ]


def schtasks_preview(bin_dir, platform=None, which=None, run=None):
    cmds = schtasks_create_commands(bin_dir, platform)
    return {
        "name": "schtasks",
        "files": [],
        "existing_files": {},
        "pre_commands": [],
        "post_commands": cmds,
        "commands_preview": [c["cmd"] for c in cmds],
        "notes": ["Tasks are created/replaced with /F under the folder names %s and %s." % (TASK_LOGGER, TASK_DASHBOARD)],
    }


def scheduler_preview(scheduler, bin_dir, platform=None, which=None, run=None):
    if scheduler == "systemd":
        return systemd_preview(bin_dir, platform, which, run)
    if scheduler == "cron":
        return cron_preview(bin_dir, platform, which, run)
    if scheduler == "launchd":
        return launchd_preview(bin_dir, platform, which, run)
    if scheduler == "schtasks":
        return schtasks_preview(bin_dir, platform, which, run)
    return {"name": "none", "files": [], "existing_files": {}, "pre_commands": [], "post_commands": [],
            "commands_preview": [], "notes": ["No scheduler installed. Run the commands manually or re-run setup later."]}


# ---------- setup plan ----------
def _configured_data_dir(config_file):
    """Return an explicitly configured data_dir from an existing config file."""
    path = Path(config_file)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    value = raw.get("data_dir")
    if value:
        return Path(os.path.expanduser(str(value)))
    return None


def resolve_setup_dirs(opts, cfg, platform=None):
    platform = platform or paths.platform_name()
    install_dir = Path(os.path.expanduser(str(_opt(opts, "install_dir") or paths.default_install_root())))
    app_dir = install_dir / "app"
    bin_dir = Path(os.path.expanduser(str(_opt(opts, "bin_dir") or paths.default_bin_dir())))
    config_file = Path(os.path.expanduser(str(_opt(opts, "config") or paths.default_config_file())))
    explicit_data = _opt(opts, "data_dir")
    reused_legacy = False
    if explicit_data:
        data_dir = Path(os.path.expanduser(str(explicit_data)))
    elif os.environ.get("BTL_DATA_DIR"):
        data_dir = paths.default_data_dir()
    else:
        configured_data = _configured_data_dir(config_file)
        if configured_data is not None:
            data_dir = configured_data
        else:
            clean_default = paths.default_data_dir()
            legacy = legacy_data_dir_with_csv()
            if (clean_default / "samples.csv").exists():
                data_dir = clean_default
            elif legacy is not None:
                data_dir = legacy
                reused_legacy = True
            else:
                data_dir = clean_default
    explicit_cache = _opt(opts, "cache_dir")
    cache_dir = Path(os.path.expanduser(str(explicit_cache or cfg.get("cache_dir") or paths.default_cache_dir())))
    return {
        "install_dir": install_dir,
        "app_dir": app_dir,
        "package_target": app_dir / "battery_thermal_log",
        "bin_dir": bin_dir,
        "config_file": config_file,
        "data_dir": data_dir,
        "csv_path": data_dir / "samples.csv",
        "state_path": data_dir / "state.json",
        "cache_dir": cache_dir,
        "explore_dir": cache_dir / "explore",
        "reused_legacy_data": reused_legacy,
        "legacy_data_dir": str(legacy_data_dir_with_csv() or ""),
    }


def _existing_install(dirs, platform=None):
    out = {"wrappers": {}, "legacy_scripts": [], "app": dirs["app_dir"].exists(), "config": dirs["config_file"].exists(),
           "csv": csv_summary(dirs["csv_path"]), "scheduler_existing": False}
    for name in WRAPPER_MODULES:
        p = Path(dirs["bin_dir"]) / name
        if p.exists():
            out["wrappers"][name] = "managed" if wrapper_is_managed(p) else "foreign"
        else:
            out["wrappers"][name] = None
    for old in ("battery-log.py", "battery-graph.py", "battery-backfill.py", "battery-explore"):
        p = Path(dirs["bin_dir"]) / old
        if p.exists() and old.endswith(".py"):
            out["legacy_scripts"].append(str(p))
    return out


def build_setup_plan(opts, platform=None, which=None, run=None, source_package=None):
    platform = platform or paths.platform_name()
    which = which or _which
    run = run or subprocess.run
    cfg = paths.load_config(_opt(opts, "config"))
    dirs = resolve_setup_dirs(opts, cfg, platform)
    existing = _existing_install(dirs, platform)
    existing["scheduler_units"] = {}

    # provider options: --no-* can disable features, otherwise preserve config
    provider_name = _opt(opts, "provider", "auto") or "auto"
    include_gpu = False if _opt(opts, "no_gpu", False) else bool(cfg.get("include_gpu", True))
    include_fans = False if _opt(opts, "no_fans", False) else bool(cfg.get("include_fans", True))
    dashboard_days = _opt(opts, "days", None)
    if dashboard_days is None:
        try:
            dashboard_days = float(cfg.get("dashboard_days") or 60)
        except Exception:
            dashboard_days = 60
    if dashboard_days <= 0:
        raise InstallerError("--days must be positive")
    if isinstance(dashboard_days, float) and dashboard_days == int(dashboard_days):
        dashboard_days = int(dashboard_days)
    provider_cfg = dict(cfg)
    provider_cfg.update({"include_gpu": include_gpu, "include_fans": include_fans})
    try:
        provider = create_provider(provider_name, provider_cfg)
        probe = provider.probe()
        provider_error = None
    except Exception as exc:  # noqa: BLE001
        probe = None
        provider_error = str(exc)

    scheduler_req = _opt(opts, "scheduler", "auto") or "auto"
    if _opt(opts, "no_scheduler", False):
        scheduler_req = "none"
    scheduler, scheduler_reason = detect_scheduler(scheduler_req, platform=platform, which=which, run=run)
    spreview = scheduler_preview(scheduler, dirs["bin_dir"], platform=platform, which=which, run=run)
    existing["scheduler_existing"] = bool(spreview.get("existing_files") or spreview.get("existing_block") or spreview.get("pre_commands"))

    # config merge
    existing_cfg = {}
    cfg_invalid = False
    if dirs["config_file"].exists():
        try:
            raw = json.loads(dirs["config_file"].read_text())
            if isinstance(raw, dict):
                existing_cfg = raw
            else:
                cfg_invalid = True
        except Exception:
            cfg_invalid = True
    new_cfg = dict(existing_cfg)
    new_cfg.update({
        "data_dir": str(dirs["data_dir"]),
        "cache_dir": str(dirs["cache_dir"]),
        "dashboard_days": dashboard_days,
        "include_fans": include_fans,
        "include_gpu": include_gpu,
    })
    cfg_text = json.dumps(new_cfg, indent=2, sort_keys=True) + "\n"

    # steps (ordered for apply)
    steps = []
    # 1) scheduler pre-stop commands (systemd stop old timers before data migration)
    if spreview["pre_commands"]:
        steps.append({"kind": "run_cmds", "title": "Stop existing scheduled jobs before updating", "commands": spreview["pre_commands"]})
    # 2) app copy
    src_pkg = Path(source_package).resolve() if source_package else Path(__file__).resolve().parent
    target_pkg = dirs["package_target"].resolve()
    app_needs_copy = src_pkg != target_pkg
    if app_needs_copy:
        steps.append({"kind": "copy_app", "title": "Install application files", "source": str(src_pkg), "target": str(target_pkg),
                      "detail": "Copy the battery_thermal_log package to %s" % dirs["app_dir"]})
    # 3) wrappers
    for name, module in WRAPPER_MODULES.items():
        path = Path(dirs["bin_dir"]) / name
        content = wrapper_content(module, dirs["app_dir"], dirs["config_file"])
        existing_text = _read_text(path)
        action = "unchanged" if existing_text == content else ("replace" if existing_text is not None else "create")
        steps.append({"kind": "write_wrapper", "title": "%s command wrapper (%s)" % (name, action), "path": str(path), "content": content,
                      "detail": str(path)})
    # 4) config
    existing_cfg_text = _read_text(dirs["config_file"])
    steps.append({"kind": "write_config", "title": "Write configuration%s" % ("" if existing_cfg_text is None else " (update)"), "path": str(dirs["config_file"]),
                  "content": cfg_text, "detail": "data_dir=%s, dashboard_days=%s, fans=%s, gpu=%s" % (dirs["data_dir"], dashboard_days, include_fans, include_gpu)})
    # 5) data dir / CSV
    steps.append({"kind": "mkdir", "title": "Ensure data directory", "path": str(dirs["data_dir"])})
    csv_status = existing["csv"]["status"]
    if csv_status == "legacy":
        steps.append({"kind": "migrate_csv", "title": "Migrate existing CSV header to canonical NVMe column names",
                      "path": str(dirs["csv_path"]), "detail": "Rows are unchanged; a timestamped .bak backup is created next to the CSV."})
    elif csv_status in ("missing",):
        steps.append({"kind": "ensure_csv", "title": "Create CSV header", "path": str(dirs["csv_path"])})
    elif csv_status == "unknown":
        steps.append({"kind": "error", "title": "CSV header is not recognized", "path": str(dirs["csv_path"]),
                      "detail": "Refusing to modify %s; move it aside or fix its header before installing." % dirs["csv_path"]})
    # 6) scheduler files / post commands
    for file_step in spreview["files"]:
        steps.append({"kind": "write_file", "title": "Write %s" % file_step["description"], "path": file_step["path"],
                      "content": file_step["content"], "description": file_step["description"], "managed": True})
    if scheduler == "cron":
        steps.append({"kind": "cron_install", "title": "Install crontab entries", "block": spreview["block"]})
    if spreview["post_commands"]:
        steps.append({"kind": "run_cmds", "title": "Reload / enable scheduler (%s)" % scheduler, "commands": spreview["post_commands"]})
    # 7) verification runs
    if not _opt(opts, "no_verify", False):
        if app_needs_copy or True:
            steps.append({"kind": "run", "title": "Log one sample now to verify", "cmd": task_command(Path(dirs["bin_dir"]) / "battery-log", platform),
                          "detail": "Runs the installed battery-log wrapper once"})
        steps.append({"kind": "run", "title": "Generate dashboard now", "cmd": task_command(Path(dirs["bin_dir"]) / "battery-graph", platform),
                      "detail": "Creates %s" % (dirs["data_dir"] / "battery.html")})
    return {
        "version": __version__,
        "platform": platform,
        "host": _host(),
        "dirs": dirs,
        "existing": existing,
        "probe": probe,
        "provider_error": provider_error,
        "provider_name": provider_name,
        "scheduler": scheduler,
        "scheduler_reason": scheduler_reason,
        "scheduler_preview": spreview,
        "steps": steps,
        "options": {"include_fans": include_fans, "include_gpu": include_gpu, "dashboard_days": dashboard_days,
                    "config_invalid": cfg_invalid, "dry_run": bool(_opt(opts, "dry_run", False)), "yes": bool(_opt(opts, "yes", False)),
                    "no_verify": bool(_opt(opts, "no_verify", False))},
    }


def print_scan(plan, out=sys.stdout):
    dirs = plan["dirs"]
    print("Platform: %s · host: %s" % (plan["platform"], plan["host"]), file=out)
    probe = plan["probe"]
    if probe:
        print("Provider: %s (%s)" % (probe["provider"], probe["display_name"]), file=out)
        print("  Found:", file=out)
        if probe["found"]:
            for item in probe["found"]:
                print("    - " + item, file=out)
        else:
            print("    - none", file=out)
        if probe.get("missing"):
            print("  Not available / optional:", file=out)
            for item in probe["missing"]:
                print("    - " + item, file=out)
        if probe.get("notes"):
            print("  Notes:", file=out)
            for item in probe["notes"]:
                print("    - " + item, file=out)
    else:
        print("Provider scan failed: %s" % plan.get("provider_error"), file=out)
    csv = plan["existing"]["csv"]
    if plan["existing"]["app"]:
        app_state = "installed at %s" % dirs["app_dir"]
    else:
        app_state = "not installed"
    print("Existing installation: %s" % app_state, file=out)
    if dirs["reused_legacy_data"]:
        print("Existing data: reusing legacy directory %s" % dirs["data_dir"], file=out)
    else:
        print("Data directory: %s" % dirs["data_dir"], file=out)
    if csv["exists"]:
        range_text = ""
        if csv["first_iso"] and csv["last_iso"]:
            range_text = " · %s → %s" % (csv["first_iso"], csv["last_iso"])
        print("  samples.csv: %s rows · %.0f KB · schema %s%s" % (csv["rows"], csv["size"] / 1024.0, csv["status"], range_text), file=out)
    else:
        print("  samples.csv: not created yet", file=out)
    print("  config.json: %s" % ("present" if plan["existing"]["config"] else "not present"), file=out)
    if plan["existing"].get("legacy_scripts"):
        print("  Legacy scripts detected (not removed): " + ", ".join(plan["existing"]["legacy_scripts"]), file=out)
    print("Scheduler: %s — %s" % (plan["scheduler"], plan["scheduler_reason"]), file=out)


def print_steps(plan, out=sys.stdout):
    for idx, step in enumerate(plan["steps"], start=1):
        kind = step["kind"]
        title = step.get("title", kind)
        print("  %2d. %s" % (idx, title), file=out)
        if kind in ("copy_app", "write_wrapper", "write_config", "write_file", "migrate_csv", "ensure_csv", "cron_install", "mkdir", "run", "run_cmds", "error", "write_file"):
            if step.get("detail"):
                print("      %s" % step["detail"], file=out)
            elif step.get("path"):
                print("      %s" % step["path"], file=out)
        elif step.get("detail"):
            print("      %s" % step["detail"], file=out)
        if kind == "run_cmds":
            for c in step.get("commands", []):
                print("      $ %s%s" % (_cmd_display(c["cmd"]), "  (best effort)" if c.get("ignore_failure") else ""), file=out)
        if kind == "cron_install":
            for line in step["block"].splitlines():
                print("      " + line, file=out)
        if kind == "run":
            print("      $ %s" % _cmd_display(step["cmd"]), file=out)


def print_setup_plan(plan, out=sys.stdout, banner=True):
    if banner:
        print("Battery & Thermal Log v%s — setup plan" % plan["version"], file=out)
        print("=" * 52, file=out)
        print_scan(plan, out)
        print("", file=out)
        print("Planned changes:", file=out)
        print_steps(plan, out)
        notes = []
        sp = plan.get("scheduler_preview") or {}
        notes.extend(sp.get("notes") or [])
        if plan["existing"].get("config") and plan["options"].get("config_invalid"):
            notes.append("Existing config is not valid JSON; a backup will be kept and replaced.")
        notes.append("Files replaced outside the app folder are backed up under %s." % (Path(plan["dirs"]["install_dir"]) / "backups"))
        notes.append("The CSV log is never truncated; older rows are preserved.")
        notes.append("Uninstall later with: battery-thermal-log uninstall")
        print("", file=out)
        print("Notes:", file=out)
        for n in notes:
            print("  - " + n, file=out)
        if plan["options"].get("dry_run"):
            print("", file=out)
            print("Dry run — no changes were made.", file=out)


# ---------- apply ----------
def _backup_file(path, backup_root, counter):
    path = Path(path)
    if not path.exists():
        return None
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
        dest = backup_root / path.name
        while dest.exists():
            counter[0] += 1
            dest = backup_root / ("%d_%s" % (counter[0], path.name))
        shutil.copy2(path, dest)
        return str(dest)
    except OSError:
        return None


def _run_step_command(step, run, out):
    run = run or subprocess.run
    for c in step.get("commands", []):
        cmd = c["cmd"]
        label = c.get("label") or _cmd_display(cmd)
        print("  $ %s" % _cmd_display(cmd), file=out)
        try:
            res = run(cmd, capture_output=True, text=True, timeout=60)
        except Exception as exc:  # noqa: BLE001
            if c.get("ignore_failure"):
                print("    (ignored: %s)" % exc, file=out)
                continue
            raise InstallerError("%s failed: %s" % (label, exc))
        if res.returncode != 0:
            err = ((res.stderr or "") + (res.stdout or "")).strip()
            if c.get("ignore_failure"):
                print("    (ignored exit %s%s)" % (res.returncode, ": " + err.splitlines()[-1][:140] if err else ""), file=out)
                continue
            raise InstallerError("%s failed (exit %s): %s" % (label, res.returncode, err[:300] if err else "no output"))


def apply_setup_plan(plan, run=None, out=sys.stdout):
    run = run or subprocess.run
    # Preflight blocking errors before touching the system. Otherwise a plan
    # with an error after early steps (e.g. an unknown CSV header) would stop
    # timers and write wrappers/config before finally failing.
    error_steps = [s for s in plan["steps"] if s["kind"] == "error"]
    if error_steps:
        raise InstallerError(error_steps[0].get("detail") or "Plan contains an error")
    dirs = plan["dirs"]
    backup_root = Path(dirs["install_dir"]) / "backups" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    counter = [0]
    warnings = []
    for step in plan["steps"]:
        kind = step["kind"]
        if kind == "error":
            raise InstallerError(step.get("detail") or "Plan contains an error")
        if kind == "mkdir":
            Path(step["path"]).mkdir(parents=True, exist_ok=True)
            print("  ensured directory %s" % step["path"], file=out)
        elif kind == "copy_app":
            src, dst = Path(step["source"]), Path(step["target"])
            if src.resolve() == dst.resolve():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"))
            print("  installed app files -> %s" % dst, file=out)
        elif kind == "write_wrapper":
            path = Path(step["path"])
            old = _read_text(path)
            if old == step["content"]:
                print("  up to date: %s" % path, file=out)
                continue
            if old is not None:
                b = _backup_file(path, backup_root, counter)
                if b:
                    print("  backed up %s -> %s" % (path, b), file=out)
            write_text_atomic(path, step["content"], mode=0o755)
            print("  wrote wrapper %s" % path, file=out)
        elif kind == "write_config":
            path = Path(step["path"])
            old = _read_text(path)
            if old == step["content"]:
                print("  up to date: %s" % path, file=out)
                continue
            if old is not None:
                b = _backup_file(path, backup_root, counter)
                if b:
                    print("  backed up %s -> %s" % (path, b), file=out)
            write_text_atomic(path, step["content"])
            print("  wrote config %s" % path, file=out)
        elif kind == "ensure_csv":
            created = schema.ensure_csv_file(step["path"])
            print("  %s CSV header %s" % ("created" if created else "kept existing", step["path"]), file=out)
        elif kind == "migrate_csv":
            try:
                res = schema.migrate_csv(step["path"], backup=True)
            except schema.SchemaError as exc:
                raise InstallerError(str(exc))
            if res.get("migrated"):
                print("  migrated CSV header %s (backup: %s)" % (step["path"], res.get("backup")), file=out)
            else:
                print("  CSV header already canonical: %s" % step["path"], file=out)
        elif kind == "write_file":
            path = Path(step["path"])
            old = _read_text(path)
            if old == step["content"]:
                print("  up to date: %s" % path, file=out)
                continue
            if old is not None:
                b = _backup_file(path, backup_root, counter)
                if b:
                    print("  backed up %s -> %s" % (path, b), file=out)
            write_text_atomic(path, step["content"])
            print("  wrote %s" % path, file=out)
        elif kind == "cron_install":
            which = _which("crontab")
            if not which:
                raise InstallerError("crontab command not found; install cron or re-run with --scheduler systemd/none")
            try:
                cur = _run_capture(["crontab", "-l"], run=run, timeout=10)
                existing_text = cur.stdout if cur.returncode == 0 else ""
            except Exception:
                existing_text = ""
            new_text = merge_crontab(existing_text, step["block"])
            print("  installing crontab entries (existing lines preserved)", file=out)
            res = run(["crontab", "-"], input=new_text, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                raise InstallerError("crontab update failed: %s" % ((res.stderr or "").strip() or "exit %s" % res.returncode))
        elif kind == "run_cmds":
            _run_step_command(step, run, out)
        elif kind == "run":
            print("  $ %s" % _cmd_display(step["cmd"]), file=out)
            try:
                res = run(step["cmd"], capture_output=True, text=True, timeout=120)
            except Exception as exc:  # noqa: BLE001
                warnings.append("%s: %s" % (step["title"], exc))
                print("    warning: %s" % exc, file=out)
                continue
            out_text = ((res.stdout or "") + (res.stderr or "")).strip()
            if res.returncode != 0:
                warnings.append("%s failed (exit %s): %s" % (step["title"], res.returncode, out_text[:200]))
                print("    warning: exit %s %s" % (res.returncode, out_text[:200]), file=out)
            else:
                if out_text:
                    print("    " + out_text.splitlines()[-1][:220], file=out)
        else:
            raise InstallerError("Unknown plan step: %s" % kind)
    applied = [s for s in plan["steps"] if s["kind"] in ("copy_app", "write_wrapper", "write_config", "write_file", "migrate_csv", "cron_install", "mkdir", "run_cmds")]
    if applied and backup_root.exists():
        print("Backups from this run: %s" % backup_root, file=out)
    return {"ok": not warnings, "warnings": warnings, "backup_root": str(backup_root) if backup_root.exists() else None}


# ---------- uninstall plan ----------
def _detect_installed_schedulers(dirs, platform, which, run):
    """Detect scheduler artifacts that actually belong to this installation."""
    found = []
    if platform == "linux":
        sp = systemd_preview(dirs["bin_dir"], platform=platform, which=which, run=run)
        if any(Path(f["path"]).exists() for f in sp["files"]):
            found.append("systemd")
    if platform == "macos":
        lp = launchd_preview(dirs["bin_dir"], platform=platform, which=which, run=run)
        if any(Path(f["path"]).exists() for f in lp["files"]):
            found.append("launchd")
    cp = cron_preview(dirs["bin_dir"], platform=platform, which=which, run=run)
    if cp.get("existing_block"):
        found.append("cron")
    if platform == "windows" and which("schtasks"):
        for task in (TASK_LOGGER, TASK_DASHBOARD):
            try:
                res = _run_capture(["schtasks", "/Query", "/TN", task], run=run, timeout=10)
                if res.returncode == 0:
                    found.append("schtasks")
                    break
            except Exception:
                pass
    return found


def build_uninstall_plan(opts, platform=None, which=None, run=None):
    platform = platform or paths.platform_name()
    which = which or _which
    run = run or subprocess.run
    cfg = paths.load_config(_opt(opts, "config"))
    dirs = resolve_setup_dirs(opts, cfg, platform)
    existing = _existing_install(dirs, platform)
    scheduler_req = _opt(opts, "scheduler", "auto") or "auto"
    if scheduler_req == "auto":
        schedulers = _detect_installed_schedulers(dirs, platform, which, run)
        if schedulers:
            scheduler = ", ".join(schedulers)
            reason = "detected existing scheduler: " + scheduler
        else:
            scheduler = "none"
            reason = "no installed battery-thermal-log scheduler found"
    else:
        scheduler, reason = detect_scheduler(scheduler_req, platform=platform, which=which, run=run)
        schedulers = [scheduler] if scheduler not in ("none", "") else []
    keep_config = bool(_opt(opts, "keep_config", False))
    purge_data = bool(_opt(opts, "purge_data", False))
    steps = []
    for sched in schedulers:
        spreview = scheduler_preview(sched, dirs["bin_dir"], platform=platform, which=which, run=run)
        if sched == "systemd":
            pre = [{"cmd": ["systemctl", "--user", "stop", "battery-log.timer", "battery-graph.timer"], "ignore_failure": True, "label": "Stop battery timers"}]
            pre += [{"cmd": ["systemctl", "--user", "disable", "battery-log.timer", "battery-graph.timer"], "ignore_failure": True, "label": "Disable battery timers"}]
            steps.append({"kind": "run_cmds", "title": "Stop/disable systemd user timers", "commands": pre})
            for step in spreview["files"]:
                steps.append({"kind": "remove_file", "title": "Remove %s" % step["description"], "path": step["path"]})
            steps.append({"kind": "run_cmds", "title": "Reload systemd user units", "commands": [{"cmd": ["systemctl", "--user", "daemon-reload"], "ignore_failure": True, "label": "Reload systemd user units"}]})
        elif sched == "cron":
            steps.append({"kind": "cron_remove", "title": "Remove battery-thermal-log crontab block", "detail": "Other crontab lines are preserved."})
        elif sched == "launchd":
            uid = os.getuid() if hasattr(os, "getuid") else 501
            for step in spreview["files"]:
                steps.append({"kind": "run_cmds", "title": "Unload launchd agent %s" % Path(step["path"]).name,
                              "commands": [{"cmd": ["launchctl", "bootout", "gui/%s" % uid, step["path"]], "ignore_failure": True, "label": "Unload %s" % Path(step["path"]).name}]})
                steps.append({"kind": "remove_file", "title": "Remove %s" % Path(step["path"]).name, "path": step["path"]})
        elif sched == "schtasks":
            steps.append({"kind": "run_cmds", "title": "Delete Windows scheduled tasks", "commands": [
                {"cmd": ["schtasks", "/Delete", "/TN", TASK_LOGGER, "/F"], "ignore_failure": True, "label": "Delete logger task"},
                {"cmd": ["schtasks", "/Delete", "/TN", TASK_DASHBOARD, "/F"], "ignore_failure": True, "label": "Delete dashboard task"},
            ]})
    for name in WRAPPER_MODULES:
        p = Path(dirs["bin_dir"]) / name
        if p.exists():
            if wrapper_is_managed(p):
                steps.append({"kind": "remove_file", "title": "Remove command wrapper %s" % name, "path": str(p)})
            else:
                steps.append({"kind": "skip", "title": "Skip %s (not managed by this installer)" % name, "path": str(p)})
    if dirs["app_dir"].exists():
        steps.append({"kind": "remove_tree", "title": "Remove installed app files", "path": str(dirs["app_dir"])})
    if dirs["config_file"].exists() and not keep_config:
        steps.append({"kind": "remove_file", "title": "Remove config.json", "path": str(dirs["config_file"])})
    elif keep_config:
        steps.append({"kind": "skip", "title": "Keep config.json", "path": str(dirs["config_file"])})
    if purge_data:
        if dirs["data_dir"].exists():
            steps.append({"kind": "remove_tree", "title": "PURGE data directory (CSV/state/dashboard/backups)", "path": str(dirs["data_dir"]), "danger": True})
        if dirs["cache_dir"].exists():
            steps.append({"kind": "remove_tree", "title": "PURGE cache directory (temporary explore files)", "path": str(dirs["cache_dir"]), "danger": True})
    else:
        steps.append({"kind": "skip", "title": "Keep data directory (CSV, state, dashboard, backups)", "path": str(dirs["data_dir"])})
        steps.append({"kind": "skip", "title": "Keep cache directory", "path": str(dirs["cache_dir"])})
    return {"version": __version__, "platform": platform, "host": _host(), "dirs": dirs, "existing": existing,
            "scheduler": scheduler, "scheduler_reason": reason, "steps": steps,
            "options": {"keep_config": keep_config, "purge_data": purge_data, "dry_run": bool(_opt(opts, "dry_run", False)),
                        "yes": bool(_opt(opts, "yes", False))}}


def print_uninstall_plan(plan, out=sys.stdout):
    print("Battery & Thermal Log v%s — uninstall plan" % plan["version"], file=out)
    print("Platform: %s · scheduler: %s" % (plan["platform"], plan["scheduler"]), file=out)
    print("Will do:", file=out)
    for i, step in enumerate(plan["steps"], start=1):
        print("  %2d. %s" % (i, step["title"]), file=out)
        if step.get("detail"):
            print("      %s" % step["detail"], file=out)
        if step["kind"] == "run_cmds":
            for c in step["commands"]:
                print("      $ %s%s" % (_cmd_display(c["cmd"]), "  (best effort)" if c.get("ignore_failure") else ""), file=out)
    if plan["options"].get("dry_run"):
        print("Dry run — no changes were made.", file=out)


def apply_uninstall_plan(plan, run=None, out=sys.stdout):
    run = run or subprocess.run
    errors = []
    for step in plan["steps"]:
        kind = step["kind"]
        if kind == "skip":
            print("  kept: %s" % step.get("path", ""), file=out)
        elif kind == "run_cmds":
            try:
                _run_step_command(step, run, out)
            except InstallerError as exc:
                errors.append(str(exc))
                print("    warning: %s" % exc, file=out)
        elif kind == "remove_file":
            p = Path(step["path"])
            try:
                if p.exists():
                    p.unlink()
                    print("  removed %s" % p, file=out)
            except OSError as exc:
                errors.append(str(exc)); print("    warning: could not remove %s: %s" % (p, exc), file=out)
        elif kind == "remove_tree":
            p = Path(step["path"])
            try:
                if p.exists():
                    shutil.rmtree(p)
                    print("  removed %s" % p, file=out)
            except OSError as exc:
                errors.append(str(exc)); print("    warning: could not remove %s: %s" % (p, exc), file=out)
        elif kind == "cron_remove":
            which = _which("crontab")
            if not which:
                print("  no crontab command found; skipped", file=out)
                continue
            try:
                cur = _run_capture(["crontab", "-l"], run=run, timeout=10)
                existing_text = cur.stdout if cur.returncode == 0 else ""
            except Exception:
                existing_text = ""
            cleaned = CRON_BLOCK_RE.sub("", existing_text).strip()
            if cleaned:
                cleaned += "\n"
            res = run(["crontab", "-"], input=cleaned, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                errors.append("crontab cleanup failed")
                print("    warning: crontab cleanup failed", file=out)
            else:
                print("  removed battery-thermal-log block from crontab", file=out)
    return {"ok": not errors, "errors": errors}


# ---------- status / scan helpers ----------
def build_scan_plan(opts, platform=None, which=None, run=None):
    """Same as setup plan but read-only (used by scan/doctor/status)."""
    return build_setup_plan(opts, platform=platform, which=which, run=run)
