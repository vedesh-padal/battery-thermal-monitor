"""Sensor providers for each operating system."""

from .base import BaseProvider, RawSample, TEMP_KEYS, FAN_KEYS


def provider_choices():
    return ("auto", "linux", "macos", "windows")


def create_provider(name="auto", config=None):
    """Create a provider for the current OS or an explicit name."""
    config = config or {}
    from ..paths import platform_name

    plat = platform_name()
    if name in (None, "", "auto"):
        name = {"linux": "linux", "macos": "macos", "windows": "windows"}.get(plat)
        if name is None:
            raise RuntimeError("Unsupported operating system: %s" % plat)
    if name == "linux":
        from .linux import LinuxProvider
        return LinuxProvider(config)
    if name == "macos":
        from .macos import MacOSProvider
        return MacOSProvider(config)
    if name == "windows":
        from .windows import WindowsProvider
        return WindowsProvider(config)
    raise ValueError("Unknown provider %r (choose from auto, linux, macos, windows)" % (name,))


__all__ = ["BaseProvider", "RawSample", "TEMP_KEYS", "FAN_KEYS", "create_provider", "provider_choices"]
