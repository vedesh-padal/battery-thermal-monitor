"""Platform-aware default paths and simple JSON configuration handling."""

from __future__ import annotations

import json
import os
import platform
import sys
from pathlib import Path

APP_NAME = "battery-thermal-log"
APP_TITLE = "Battery & Thermal Log"

DEFAULT_CONFIG = {
    "data_dir": None,
    "cache_dir": None,
    "dashboard_days": 60,
    "include_gpu": True,
    "include_fans": True,
    "query_nvidia_smi": True,
}


def platform_name():
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt" or sys.platform.startswith("win"):
        return "windows"
    return sys.platform


def _home():
    return Path(os.path.expanduser("~"))


def _xdg(env_name, fallback_rel):
    value = os.environ.get(env_name)
    if value:
        return Path(os.path.expanduser(value))
    return _home() / fallback_rel


def hostname():
    try:
        return (platform.node() or "").split(".")[0] or "this machine"
    except Exception:
        return "this machine"


def default_install_root():
    """Directory that holds the installed app copy (and backups)."""
    env = os.environ.get("BTL_INSTALL_DIR")
    if env:
        return Path(os.path.expanduser(env))
    p = platform_name()
    if p == "macos":
        return _home() / "Library" / "Application Support" / APP_NAME
    if p == "windows":
        base = os.environ.get("LOCALAPPDATA") or str(_home() / "AppData" / "Local")
        return Path(base) / APP_NAME
    return _xdg("XDG_DATA_HOME", ".local/share") / APP_NAME


def default_data_dir():
    env = os.environ.get("BTL_DATA_DIR")
    if env:
        return Path(os.path.expanduser(env))
    return default_install_root() / "data"


def default_cache_dir():
    env = os.environ.get("BTL_CACHE_DIR")
    if env:
        return Path(os.path.expanduser(env))
    p = platform_name()
    if p == "macos":
        return _home() / "Library" / "Caches" / APP_NAME
    if p == "windows":
        base = os.environ.get("LOCALAPPDATA") or str(_home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "cache"
    return _xdg("XDG_CACHE_HOME", ".cache") / APP_NAME


def default_config_file():
    env = os.environ.get("BTL_CONFIG_FILE")
    if env:
        return Path(os.path.expanduser(env))
    p = platform_name()
    if p == "macos":
        return _home() / "Library" / "Application Support" / APP_NAME / "config.json"
    if p == "windows":
        base = os.environ.get("APPDATA") or str(_home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME / "config.json"
    return _xdg("XDG_CONFIG_HOME", ".config") / APP_NAME / "config.json"


def default_bin_dir():
    env = os.environ.get("BTL_BIN_DIR")
    if env:
        return Path(os.path.expanduser(env))
    if platform_name() == "windows":
        return default_install_root() / "bin"
    return _home() / ".local" / "bin"


def legacy_data_dirs():
    """Old data folders created by earlier HP-Omen-specific versions."""
    if platform_name() != "linux":
        return []
    data_home = _xdg("XDG_DATA_HOME", ".local/share")
    return [data_home / "battery-log"]


def config_file_path(explicit=None):
    if explicit:
        return Path(os.path.expanduser(str(explicit)))
    return default_config_file()


def load_config(path=None):
    """Load JSON config + defaults + environment overrides."""
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = config_file_path(path)
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text())
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    if not cfg.get("data_dir"):
        cfg["data_dir"] = str(default_data_dir())
    if not cfg.get("cache_dir"):
        cfg["cache_dir"] = str(default_cache_dir())
    # Environment overrides win over the config file.
    if os.environ.get("BTL_DATA_DIR"):
        cfg["data_dir"] = str(default_data_dir())
    if os.environ.get("BTL_CACHE_DIR"):
        cfg["cache_dir"] = str(default_cache_dir())
    cfg["config_file"] = str(cfg_path)
    return cfg


def save_config(cfg, path=None):
    cfg_path = config_file_path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data = {k: v for k, v in cfg.items() if k not in ("config_file",)}
    tmp = str(cfg_path) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, cfg_path)
    return cfg_path


def resolve_data_dir(explicit=None, config=None, create=False):
    if explicit:
        path = Path(os.path.expanduser(str(explicit)))
    else:
        cfg = config if config is not None else load_config()
        path = Path(os.path.expanduser(str(cfg.get("data_dir") or default_data_dir())))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def resolve_cache_dir(explicit=None, config=None, create=False):
    if explicit:
        path = Path(os.path.expanduser(str(explicit)))
    else:
        cfg = config if config is not None else load_config()
        path = Path(os.path.expanduser(str(cfg.get("cache_dir") or default_cache_dir())))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path
