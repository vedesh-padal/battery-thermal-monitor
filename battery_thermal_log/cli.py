"""`battery-thermal-log` command: setup, scan/doctor, status and uninstall."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

from . import __version__, installer, paths, schema
from .providers import provider_choices


def _ask_yes(prompt, default=False):
    suffix = " [Y/n]: " if default else " [y/N]: "
    try:
        ans = input(prompt + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not ans:
        return default
    if ans in ("y", "yes"):
        return True
    if ans in ("n", "no"):
        return False
    return _ask_yes(prompt, default)


def _add_common(p):
    p.add_argument("--config", default=None, help="path to config.json")
    p.add_argument("--data-dir", default=None, help="override the data directory")
    p.add_argument("--cache-dir", default=None, help="override the cache directory")
    p.add_argument("--install-dir", default=None, help="override the install directory (default: user data dir)")
    p.add_argument("--bin-dir", default=None, help="override the command wrapper directory (default: ~/.local/bin)")
    p.add_argument("--provider", choices=list(provider_choices()), default="auto", help="sensor provider (default: auto)")
    p.add_argument("--scheduler", choices=list(installer.SCHEDULERS), default="auto", help="scheduler to use (default: auto)")
    p.add_argument("--no-gpu", action="store_true", help="disable GPU temperature logging")
    p.add_argument("--no-fans", action="store_true", help="disable fan speed logging")
    p.add_argument("--days", type=float, default=None, help="days embedded in the default dashboard (default: 60)")
    p.add_argument("--dry-run", action="store_true", help="print the plan without changing anything")
    p.add_argument("--yes", action="store_true", help="apply without asking for confirmation")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="battery-thermal-log",
        description="Local-first battery, temperature, fan and battery-health logging with an interactive offline dashboard.",
    )
    parser.add_argument("--version", action="version", version="battery-thermal-log " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="command")

    p_setup = sub.add_parser("setup", help="scan this machine, show a plan, then install")
    _add_common(p_setup)
    p_setup.add_argument("--no-scheduler", action="store_true", help="do not install a scheduler (systemd/cron/launchd/Task Scheduler)")
    p_setup.add_argument("--no-verify", action="store_true", help="skip the initial sample/dashboard verification run")

    p_scan = sub.add_parser("scan", help="scan sensors, existing install and scheduler (no changes)")
    _add_common(p_scan)

    p_doc = sub.add_parser("doctor", help="alias for scan with checks (no changes)")
    _add_common(p_doc)

    p_status = sub.add_parser("status", help="show installed files, CSV and dashboard status")
    _add_common(p_status)

    p_un = sub.add_parser("uninstall", help="show an uninstall plan, then remove the app and scheduler")
    _add_common(p_un)
    p_un.add_argument("--keep-config", action="store_true", help="keep config.json")
    p_un.add_argument("--purge-data", action="store_true", help="also delete the data and cache directories (including CSV history)")
    return parser


def cmd_setup(args):
    plan = installer.build_setup_plan(args)
    installer.print_setup_plan(plan)
    if args.dry_run:
        return 0
    if not args.yes:
        print()
        if not _ask_yes("Apply these changes?", False):
            print("Cancelled. No changes were made.")
            return 0
    print()
    print("Applying...")
    try:
        res = installer.apply_setup_plan(plan)
    except installer.InstallerError as exc:
        print("Setup failed: %s" % exc, file=sys.stderr)
        print("Some changes may already have been applied; fix the issue above or run `battery-thermal-log uninstall` to clean up.", file=sys.stderr)
        return 1
    print()
    if res.get("warnings"):
        print("Setup completed with warnings:")
        for w in res["warnings"]:
            print("  - " + w)
    else:
        print("Setup complete.")
    dirs = plan["dirs"]
    print("  Commands: %s" % dirs["bin_dir"])
    print("  Config:   %s" % dirs["config_file"])
    print("  Data:     %s" % dirs["data_dir"])
    print("  Dashboard:%s" % (dirs["data_dir"] / "battery.html"))
    print("  Scheduler: %s (%s)" % (plan["scheduler"], plan["scheduler_reason"]))
    if not res.get("warnings"):
        print("Try: %s" % (Path(dirs["bin_dir"]) / "battery-explore"))
    return 0


def cmd_scan(args):
    try:
        plan = installer.build_setup_plan(args)
    except installer.InstallerError as exc:
        print("Scan failed: %s" % exc, file=sys.stderr)
        return 1
    installer.print_setup_plan(plan, banner=True)
    return 0


def cmd_status(args):
    cfg = paths.load_config(args.config)
    dirs = installer.resolve_setup_dirs(args, cfg)
    existing = installer._existing_install(dirs)
    print("battery-thermal-log v%s" % __version__)
    print("Platform: %s · host: %s" % (paths.platform_name(), paths.hostname()))
    print("Install dir: %s (%s)" % (dirs["install_dir"], "installed" if existing["app"] else "not installed"))
    wrappers = ", ".join("%s=%s" % (k, v or "missing") for k, v in existing["wrappers"].items())
    print("Wrappers: " + wrappers)
    print("Config: %s (%s)" % (dirs["config_file"], "present" if existing["config"] else "absent"))
    csv = existing["csv"]
    if csv["exists"]:
        extra = ""
        if csv["first_iso"] and csv["last_iso"]:
            extra = " · %s → %s" % (csv["first_iso"], csv["last_iso"])
        print("CSV: %s rows · %.0f KB · schema %s%s" % (csv["rows"], csv["size"] / 1024.0, csv["status"], extra))
    else:
        print("CSV: missing (%s)" % dirs["csv_path"])
    dash = Path(dirs["data_dir"]) / "battery.html"
    if dash.exists():
        m = dt.datetime.fromtimestamp(dash.stat().st_mtime).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        print("Dashboard: %s (%.0f KB, updated %s)" % (dash, dash.stat().st_size / 1024.0, m))
    else:
        print("Dashboard: missing (%s)" % dash)
    scheduler, reason = installer.detect_scheduler(args.scheduler)
    print("Scheduler: %s — %s" % (scheduler, reason))
    if existing["legacy_scripts"]:
        print("Legacy scripts: " + ", ".join(existing["legacy_scripts"]))
    return 0 if csv["exists"] else 1


def cmd_uninstall(args):
    plan = installer.build_uninstall_plan(args)
    installer.print_uninstall_plan(plan)
    if args.dry_run:
        return 0
    if not args.yes:
        print()
        if not _ask_yes("Apply this uninstall plan?", False):
            print("Cancelled. No changes were made.")
            return 0
    print()
    print("Uninstalling...")
    res = installer.apply_uninstall_plan(plan)
    print()
    if res.get("errors"):
        print("Uninstall completed with warnings:")
        for e in res["errors"]:
            print("  - " + e)
    else:
        print("Uninstall complete.")
    if not args.purge_data:
        print("Data preserved at: %s" % plan["dirs"]["data_dir"])
    return 0


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        raw = ["setup"]
    parser = build_parser()
    args = parser.parse_args(raw)
    if args.command == "setup":
        return cmd_setup(args)
    if args.command in ("scan", "doctor"):
        return cmd_scan(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "uninstall":
        return cmd_uninstall(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
