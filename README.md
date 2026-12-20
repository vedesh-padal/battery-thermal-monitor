# Battery & Thermal Log

[![tests](https://github.com/vedesh-padal/battery-thermal-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/vedesh-padal/battery-thermal-monitor/actions/workflows/tests.yml)

Local-first battery, temperature, fan and battery-health logging with a fast, interactive, **offline** dashboard.

It samples your laptop once a minute into a plain CSV, keeps a rolling 60-day dashboard snapshot (`battery.html`) that works with zero network access, and gives you a terminal explorer (`battery-explore`) for any older date range.

## Contents

- [Screenshots](#screenshots)
- [Features](#features)
- [Platform support](#platform-support)
- [Quick start](#quick-start)
  - [Linux and macOS](#linux-and-macos)
  - [Windows (PowerShell)](#windows-powershell)
  - [What setup shows and changes](#what-setup-shows-and-changes)
- [Using the dashboard](#using-the-dashboard)
- [Historical explorer: `battery-explore`](#historical-explorer-battery-explore)
- [Other commands](#other-commands)
- [How it works](#how-it-works)
  - [CSV schema (19 columns)](#csv-schema-19-columns)
  - [Config file](#config-file)
- [Privacy](#privacy)
- [Optional: T3 Code reporting](#optional-t3-code-reporting)
- [Troubleshooting](#troubleshooting)
- [Development and tests](#development-and-tests)
- [Roadmap and contributing](#roadmap-and-contributing)
- [License](#license)

## Screenshots

Screenshots use the bundled synthetic day of data (`examples/sample.csv`).

| Desktop · light | Desktop · dark (full page) | Phone |
| :---: | :---: | :---: |
| [<img src="docs/dashboard-light.jpg" alt="Light mode dashboard" width="390">](docs/dashboard-light.jpg) | [<img src="docs/dashboard-dark.jpg" alt="Full-page dark mode dashboard" width="300">](docs/dashboard-dark.jpg) | [<img src="docs/dashboard-mobile.jpg" alt="Phone layout" width="110">](docs/dashboard-mobile.jpg) |

Click any screenshot to open the full-resolution image. Dark mode shows the full page, including the panels below the fold.

## Features

- **One row per minute** in an append-only, fsynced CSV: charge, state, AC, volts, watts, energy/full capacity, CPU/GPU/chipset/WiFi/NVMe temperatures, two fan speeds, boot/event markers.
- **Self-contained interactive dashboard (`battery.html`)**
  - Trading-chart style pan/zoom: wheel or pinch zoom anchored at the cursor, drag to pan, `Box zoom` / `Shift+drag` selection, double-click reset, keyboard shortcuts.
  - Overview navigator, custom `From → To` range picker, range presets (`30m … All`), pinned cursor, two-point **Measure** tool, hover readout strip and tooltips.
  - Battery chart with AC bands, 20% reference line, shaded "no samples" gaps; temperature chart with toggleable series and peak marker; optional **More charts**: power draw, pack voltage, fan speeds.
  - **Window insight** line (charge change/rate, average power, projected empty/full, hottest sensor), **Export CSV** for the visible window, and an accessible "Data for this window" table.
  - **Battery health** panel: reported full-charge capacity over time, with all-time change since first log.
  - System / Light / Dark theme toggle, remembered view, responsive desktop / tablet / phone layout.
- **Rolling 60-day default snapshot** stays small: data is embedded gzip+base64 and inflated in the browser with `DecompressionStream`; dense windows draw one min/max envelope per pixel while hover/tooltips still read exact rows.
- **`battery-explore`**: interactive terminal tool that builds a temporary dashboard for any historical window:
  - menus, explicit dates, or natural phrases (`yesterday`, `last 2 weeks`, `overnight 14 Dec`, `Dec 1–5`, `2026-11-20..2026-11-25`, …).
  - automatic resolution (1-minute up to ~90,000 rows, 5-minute for longer ranges, 15-minute for multi-year ranges) with streaming aggregation that preserves temperature peaks.
  - writes only to a cache folder, prompts to open/delete, auto-prunes temporary files older than 24h.
- **Setup that shows its work**: `battery-thermal-log setup` scans sensors and existing installs, prints the full plan of files/units/commands, asks for confirmation, backs up files it replaces, then installs and verifies. Blocking plan errors (such as an unrecognized CSV header) stop before any changes are made, and `--dry-run` changes nothing. Re-running setup preserves existing config values unless explicitly overridden.
- **No third-party Python dependencies** — standard library only. No telemetry, no accounts, no network calls.

## Platform support

| Platform | Battery / AC | Temperatures | Fans | GPU | Scheduler | Status |
| --- | --- | --- | --- | --- | --- | --- |
| **Linux** | sysfs `power_supply` auto-discovery | hwmon: `coretemp`, `k10temp`/`zenpower`, `pch_*`, `iwlwifi`, NVMe `Composite`, CPU thermal-zone fallback; AMD/Nouveau hwmon | any hwmon `fan*_input` (HP, ASUS, ThinkPad, Dell, generic; first two) | `nvidia-smi` (only while awake), `amdgpu`/`nouveau` hwmon | systemd `--user` timers, crontab fallback | **Tested** on Ubuntu 26.04 (HP Omen 15: coretemp, 3 NVMe, NVIDIA RTX 2060, HP fans). Other systemd distros and laptops should work via auto-discovery; non-systemd distros can use cron. |
| **macOS** | `pmset -g batt`, `ioreg` for voltage/energy estimates | CPU via optional Intel-only `osx-cpu-temp`; GPU via `nvidia-smi` if present | not yet (needs SMC helper) | `nvidia-smi` | user LaunchAgents (`launchd`) | **Experimental** — battery/AC/voltage verified on Apple Silicon M1; CPU/GPU/fan/NVMe sensors stay blank unless an optional/working helper is available; installer/scheduler still needs real-hardware verification. |
| **Windows** | PowerShell CIM `Win32_Battery` + `root/wmi` battery classes | Optional **LibreHardwareMonitor** WMI (`root/LibreHardwareMonitor`): CPU, GPU, NVMe/drives | Optional LibreHardwareMonitor WMI | `nvidia-smi` or LHM | Task Scheduler (`schtasks`) | **Experimental** — parser/plan tested, not yet tested on physical Windows hardware. |

Requirements: Python **3.10+**, a modern browser for the dashboard (anything with `DecompressionStream`: current Chrome/Edge, Firefox 113+, Safari 16.4+), and **no root/admin** for Linux logging. macOS/Windows are best-effort portable providers; Linux was the original target and is the tested path.

**macOS sensor notes:** Battery charge, AC state, voltage and energy/full-capacity estimates come from `pmset` and `ioreg` and work on Apple Silicon without extra tools. There is no generic built-in macOS temperature API: `osx-cpu-temp` is Intel-only and reports `0.0°C` on Apple Silicon (such invalid readings are ignored and left blank). GPU readings use `nvidia-smi` only (Intel Macs with NVIDIA GPUs); NVMe SMART needs `smartctl` plus admin privileges and may not be available on Apple Silicon; WiFi/PCH are Linux-specific sensor labels; fan speeds need an SMC helper, and fanless models have no fan reading. Blank cells are expected when a helper is absent or unusable.

## Quick start

Linux is the tested path. macOS and Windows use the same installer flow and are currently **experimental** (parser/plan tested, not yet tested on physical hardware — see [Platform support](#platform-support)).

### Linux and macOS

```bash
# from the repository folder
./bin/battery-thermal-log setup --dry-run    # scan sensors, existing install, data; print the exact plan
./bin/battery-thermal-log setup              # review the plan, confirm y, install app + wrappers + scheduler
```

`python3 bin/battery-thermal-log ...` works too if the repo-local launchers are not executable. On Linux, setup installs wrappers into `~/.local/bin` and systemd `--user` timers (or a crontab block if systemd user services are unavailable). On macOS, it installs wrappers into `~/.local/bin` and user LaunchAgents (`launchd`).

Make sure `~/.local/bin` is on your `PATH` (for example, add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile), then:

```bash
battery-log            # append one sample now (the scheduler runs this every minute at :00)
battery-graph          # regenerate battery.html now (scheduler runs this every minute at :05)
battery-explore        # interactive temporary explorer for historical ranges
battery-thermal-log    # setup / scan / doctor / status / uninstall
```

If you choose a custom `--bin-dir`, run the commands from that directory instead.

### Windows (PowerShell)

```powershell
# from the repository folder
py bin\battery-thermal-log setup --dry-run    # scan sensors, existing install, data; print the exact plan
py bin\battery-thermal-log setup              # review the plan, confirm y, install app + wrappers + scheduled tasks
```

If `py` is not available, use `python` instead. Setup creates Windows Task Scheduler tasks and writes command wrappers to `%LOCALAPPDATA%\battery-thermal-log\bin` (not added to `PATH` automatically). Run installed wrappers through Python:

```powershell
py "$env:LOCALAPPDATA\battery-thermal-log\bin\battery-log"            # append one sample now
py "$env:LOCALAPPDATA\battery-thermal-log\bin\battery-graph"          # regenerate battery.html now
py "$env:LOCALAPPDATA\battery-thermal-log\bin\battery-explore"        # interactive historical explorer
py "$env:LOCALAPPDATA\battery-thermal-log\bin\battery-thermal-log" status
```

Open the dashboard at the printed path — by default:

- Linux: `~/.local/share/battery-thermal-log/data/battery.html`
- macOS: `~/Library/Application Support/battery-thermal-log/data/battery.html`
- Windows: `%LOCALAPPDATA%\battery-thermal-log\data\battery.html`

Scheduler jobs are user-level and silent; they run as short one-shot processes (no daemon) and persist across reboots by starting again when your user session logs in. They do not run before login because no root/admin service is installed. Linux systemd user timers use `Persistent=true` to catch a missed minute after downtime; macOS LaunchAgents use `RunAtLoad` with a 60-second interval; Windows uses Task Scheduler for the current user. Linux cron reports to `/dev/null`, macOS LaunchAgents discard output, and Windows wrappers run through `pythonw`; Linux systemd output goes to the user journal for debugging.

### What setup shows and changes

`setup` first prints a **scan** (what sensors/providers are available, what is optional/missing, existing data/install/scheduler) and a numbered **plan** of every change. Nothing is written until you confirm; `--dry-run` stops after the plan.

<details>
<summary><strong>Show the typical Linux plan and useful setup flags</strong></summary>

Typical Linux plan:

1. Stop any existing `battery-log.timer` / `battery-graph.timer` while updating.
2. Copy the `battery_thermal_log` package to `~/.local/share/battery-thermal-log/app`.
3. Write command wrappers `battery-log`, `battery-graph`, `battery-explore`, `battery-thermal-log` into `~/.local/bin`.
4. Write `~/.config/battery-thermal-log/config.json`.
5. Keep your configured or existing data directory (a custom `data_dir` from config, an existing default with `samples.csv`, or the discovered legacy directory). If its header uses the legacy NVMe names, migrate the header to the canonical names (rows unchanged, timestamped `.bak` backup created beside it). The CSV is never truncated.
6. Write systemd user units/timers (or the crontab block / LaunchAgents / Task Scheduler tasks) and enable/restart them.
7. Run one logger sample and one dashboard render to verify.

Existing files replaced outside the app folder are backed up under `<install-dir>/backups/<timestamp>/`. Legacy scripts such as `battery-log.py` are left untouched.

Useful setup flags:

```text
--dry-run                 print the plan only
--yes                     apply without the confirmation prompt
--scheduler auto|systemd|cron|launchd|schtasks|none
--no-scheduler            do not install/start a scheduler
--days N                  default dashboard window (default 60)
--no-gpu / --no-fans      disable optional GPU/fan logging (otherwise existing toggles are preserved on re-run)
--provider auto|linux|macos|windows   override provider detection
--data-dir / --install-dir / --bin-dir / --cache-dir / --config
--no-verify               skip the initial sample/dashboard verification run
```

</details>

`battery-thermal-log scan` (or `doctor`) shows the same scan/plan without changing anything; `status` shows installed wrappers, CSV/dashboard state and scheduler; `uninstall [--keep-config] [--purge-data] [--scheduler …]` shows and applies an uninstall plan. Uninstall detects and removes the installed scheduler entries (systemd units, crontab block, LaunchAgents or Task Scheduler tasks), managed wrappers and installed app files; data is kept by default.

## Using the dashboard

`battery.html` is a single offline file — no server, no CDN, no network. Open it in any current browser (or from T3 Code / your file manager).

- **Ranges & time**: presets `30m 1h 3h 6h 12h 24h All`, `Custom range` popover (`From`/`To`), overview navigator (drag the window, drag its edges, click elsewhere to jump).
- **Navigate**: mouse wheel / trackpad pinch / touch pinch zooms at the cursor; drag pans; `Box zoom` or `Shift+drag` selects a time box; double-click resets; `←/→` step the cursor, `+`/`−` zoom, `Home`/`End` jump to ends, `Esc` clears pin/measure/tool modes.
- **Inspect**: hover/tap updates the readout strip; click pins a point (`Clear pin` unpins); `Measure` takes two clicks and reports `Δt`, battery change and `%/h`, average power and CPU/NVMe temperature changes.
- **Charts**: battery charge with AC bands, 20% reference and shaded no-sample gaps; temperature with toggle chips (CPU, GPU, NVMe hottest, WiFi, PCH, NVMe 1/2/3) and a hottest-in-view label; `More charts` toggles power, pack voltage and fan speed.
- **Header**: theme button cycles System → Light → Dark; `Export CSV` downloads the visible window; `Refresh` reloads the latest generated snapshot.
- **Data table**: expand `Data for this window` for the latest 20 samples of the current window.

Notes:
- `All` means **all embedded data** — the rolling dashboard embeds the last 60 days by default (config `dashboard_days` / `--days`). Use `battery-explore` for older windows or all history.
- The page is a snapshot regenerated every minute by the scheduler; `Refresh` reloads the file from disk.
- The default range adapts to the most recent continuous sampling run (30m → 1h → 3h), and your last view/range/series choices and theme are remembered in `localStorage`.

## Historical explorer: `battery-explore`

```bash
battery-explore
```

Interactive flow: prints available history and examples, offers a menu (last 24h / 7d / 30d / explicit dates / typed phrase / entire history / quit) or accepts a phrase directly. It shows `Interpreted as: …` and asks to confirm, suggests a resolution, previews row count/estimated size, generates a **temporary** HTML in `<cache-dir>/explore/`, asks whether to open it in the browser and whether to delete it now. Files left behind are auto-pruned on the next run after 24 hours; other files in the cache directory are never touched.

Supported phrase examples:

```text
yesterday        today             last 3 days       last 2 weeks
last month       this week         last week         this month
December         Nov               Nov 2026
1 Dec to 5 Dec   Dec 1–5           Dec 30 to Jan 2
2026-11-20..2026-11-25
14 Dec 22:00 to 15 Dec 06:00      overnight 14 Dec
all
```

Invalid input (unknown words, `32 Dec`, `Feb 30`, `2026-13-01`, reversed dates, out-of-range windows) prints a friendly message and re-prompts (or exits with code 2 in non-interactive mode) — never a traceback.

Explicit dates accept `YYYY-MM-DD`, `YYYY-MM-DD HH:MM`, `20 Nov 2026`, `Nov 20 2026 14:30`, etc. Date-only ends cover 23:59:59; a blank end at the explicit-date prompt means the same day 23:59. Reversed explicit ranges are swapped automatically while preserving full-day bounds for date-only endpoints. Cross-year ranges work with or without an explicit year (for example, `Dec 30 to Jan 2 2027`).

Non-interactive examples:

```bash
battery-explore --phrase "overnight 14 Dec" --open
battery-explore --from "2026-11-24" --to "2026-11-30" --resolution 5m
battery-explore --from "2026-12-01 00:00" --to "2026-12-01 12:00" --output /some/path.html
battery-explore --data-dir ~/.local/share/battery-log --cache-dir /tmp/btl-cache
```

<details>
<summary><strong>Resolution, aggregation and browser-opening details</strong></summary>

Resolution:
- `auto` (default): 1-minute up to ~90,000 rows (≈60 days), 5-minute for longer ranges, 15-minute for multi-year ranges; `1m`, `5m`, `15m`, `1h` can be forced.
- Aggregated buckets average charge/volts/watts/energy/fans, **max** temperatures (so peaks survive), keep the last full capacity, and take the majority AC/state. Coarse buckets stream without holding all raw rows in memory.
- Temporary pages are clearly marked `Temporary exploration · … · delete this file when done` in the title, heading and footer; they have the same interactive features as the default dashboard.

Browser opening on Linux tries `xdg-open`, then `gio open`, then native Chrome/Chromium/Firefox/Zen/Brave/Edge directly. It stops at the first successful opener: exit code 0 counts as success even when Flatpak/sandbox warnings appear on stderr, and direct browser fallbacks are started detached so they are never killed by a timeout. If all fail, it prints the path to open manually.

</details>

## Other commands

```bash
battery-graph [--days N | --from ... --to ...] [--resolution auto|1m|5m|15m|1h]
              [--data-dir PATH] [--config PATH] [--host NAME]
              [--output PATH] [--label TEXT] [--temporary]
battery-log   [--data-dir PATH] [--config PATH] [--provider auto|linux|macos|windows] [--print-row]
battery-thermal-log {setup,scan,doctor,status,uninstall} [--help]
```

All commands accept `--data-dir` and `--config`; environment variables `BTL_DATA_DIR`, `BTL_CACHE_DIR`, `BTL_CONFIG_FILE`, `BTL_INSTALL_DIR`, `BTL_BIN_DIR` override defaults.

On Windows, invoke the installed wrappers through Python as shown in [Windows (PowerShell)](#windows-powershell).

## How it works

```text
scheduler (:00 every minute)                scheduler (:05 every minute)
  battery-log                                 battery-graph
    provider.read()                             stream CSV → keep window (default 60d)
    compute watts from energy delta             compress rows gzip → base64
    append row to samples.csv (fsync)           embed rows + all-time health transitions
    update state.json (atomic)                  write battery.html (atomic)
                                                        │
                                                        ▼
                                               browser: DecompressionStream → Canvas dashboard
                                                        ▲
battery-explore ── load range / aggregate ── render_page ─┘  (temporary HTML in cache/explore)
```

- **CSV is the source of truth.** One sample per minute; the logger serializes concurrent runs with a sidecar `samples.csv.lock` file, fsyncs appends, and writes state atomically. An unrecognized CSV header is refused rather than modified, and the CSV is never truncated or rotated by this tool.
- **Health history stays full-fidelity**: capacity transitions (`full_wh` changes) are collected separately while streaming the CSV and embedded even though the default dashboard only carries the last 60 days of rows.
- **Default snapshot**: window rows are compact arrays, gzip-compressed and base64-encoded; the browser inflates them asynchronously. Chart base layers are cached offscreen, and dense time windows draw min/max envelopes per pixel while hover/pin/measure use exact raw rows.
- **Watts** are derived from the energy delta between consecutive samples (20–180 s spans, ignoring implausible >300 W values), positive while discharging and negative while charging; first sample and post-boot samples leave watts blank.
- **Boot events (Linux)**: a new kernel boot marks `boot_clean` / `boot_unclean` by inspecting the previous boot's journal tail, so sudden shutdowns are visible in the dashboard.

### CSV schema (19 columns)

Canonical 19 columns, one row per sample:

```text
epoch, iso, soc, volts, watts, ac, state, energy_wh, full_wh, event,
cpu_c, gpu_c, pch_c, wifi_c, nvme_1_c, nvme_2_c, nvme_3_c, fan1_rpm, fan2_rpm
```

- `ac`: `1` on AC, `0` on battery. `state`: `charging`, `discharging`, `full`, `not charging`, etc.
- Missing sensors are blank cells; nothing fails when an optional sensor is absent.
- Legacy files from earlier HP-Omen-specific versions used `nvme_3b_c, nvme_3c_c, nvme_3d_c` for the same positions. All readers accept those aliases; `setup` (or the logger on first run) migrates the header to canonical names with a timestamped backup.

### Config file

`config.example.json`:

```json
{
  "data_dir": null,
  "cache_dir": null,
  "dashboard_days": 60,
  "include_gpu": true,
  "include_fans": true,
  "query_nvidia_smi": true
}
```

Setup writes the resolved config to the platform config path (`~/.config/battery-thermal-log/config.json` on Linux). Re-running setup preserves existing config values — including custom `data_dir`/`cache_dir`, `dashboard_days`, `include_gpu`/`include_fans`, `query_nvidia_smi` and unknown keys — unless explicitly overridden (for example with `--data-dir`, `--days`, `--no-gpu` or `--no-fans`). Linux battery/AC names can be forced with `battery_name` / `ac_name` (e.g. `"BAT1"`, `"AC"`) if auto-discovery picks the wrong supply.

## Privacy

Everything is local: no network calls, accounts, analytics or telemetry. `battery.html` and temporary explore files contain machine telemetry (battery, temperatures, fan speeds, hostname label, file paths) embedded inside them — treat them like any other local log when sharing. Delete temporary explore files after use; they are created in your cache directory and auto-pruned after 24 hours.

## Optional: T3 Code reporting

The logger/dashboard do not require T3 Code. If you use T3 Code, you can also ask its scheduler to post periodic battery/thermal summaries in a thread by reading the latest rows of `samples.csv`; T3 Code's own scheduled tasks are independent of the OS scheduler installed here. (The CSV columns are listed above; `nvme_hottest` is the max of `nvme_1_c..nvme_3_c`.)

## Troubleshooting

- **No sensors found / missing temperatures**: run `battery-thermal-log scan`. Missing sensors simply stay blank. On Linux, check `ls /sys/class/hwmon/hwmon*/name` and `/sys/class/power_supply/`. On macOS, battery values come from `pmset`/`ioreg`; `osx-cpu-temp` is Intel-only, NVIDIA-only GPU and `smartctl` NVMe readings do not apply to Apple Silicon, and WiFi/PCH/fans require unavailable platform helpers. On Windows, install/run LibreHardwareMonitor with WMI enabled for CPU/NVMe/fan sensors.
- **NVIDIA GPU temperature is missing**: it is only sampled while the GPU is not suspended, so sampling never wakes a sleeping dGPU and drains battery. It also requires `nvidia-smi` on `PATH`.
- **Dashboard shows "No samples in this window"**: the snapshot only embeds the last N days (`dashboard_days`, default 60). Use `battery-explore` for older ranges, or widen the time range.
- **Browser has no `DecompressionStream`**: update to a current browser (Chrome/Edge 80+, Firefox 113+, Safari 16.4+).
- **`Open in browser now?` fails**: the file is still generated; open the printed path manually. `battery-explore` falls back to native browsers (Chrome/Chromium/Firefox/Zen/Brave/Edge) only when `xdg-open`/`gio open` fails; harmless Flatpak/sandbox warnings on stderr do not trigger extra launches.
- **Commands not found after setup**: on Linux/macOS make sure `~/.local/bin` is on your `PATH`; on Windows wrappers are in `%LOCALAPPDATA%\battery-thermal-log\bin` and are run through Python (`py ...`).
- **Setup says the CSV header is unknown**: it refuses to modify unknown files, and the plan is blocked before timers, wrappers or config are changed. Move the file aside or restore the canonical/legacy header, then re-run setup.
- **Changing data location after install**: edit `data_dir` in `config.json` (and re-run setup if you used the installer) or pass `--data-dir` / `BTL_DATA_DIR`.
- **Uninstall**: `battery-thermal-log uninstall --dry-run` first; it detects and removes the installed scheduler artifacts, managed wrappers, installed app files and config, and keeps data unless `--purge-data`.

## Development and tests

```bash
python -m unittest discover -s tests -v
```

The suite covers schema migration, Linux sysfs auto-discovery (with a fake sysfs tree), macOS/Windows parsers and injected runners (including macOS not-charging state and invalid Apple Silicon 0.0°C readings), logger watts/boot/skip/repair and concurrent-run locking behavior, dashboard aggregation/embedding/empty data/state classification/gap scaling, explore phrase parsing/errors/reversed-date handling/prune/non-interactive generation, and installer plan/apply/uninstall/preflight/config-preservation/scheduler-detection behavior with fake schedulers and filesystem isolation.

Try the dashboard locally against the bundled synthetic day of data:

```bash
mkdir -p /tmp/btl-demo && cp examples/sample.csv /tmp/btl-demo/samples.csv
./bin/battery-graph --data-dir /tmp/btl-demo --host demo-laptop
# open /tmp/btl-demo/battery.html
```

<details>
<summary><strong>Repo layout</strong></summary>

```text
battery_thermal_log/
  schema.py          CSV schema, legacy aliases, migration
  paths.py           platform paths, config, env overrides
  providers/         linux.py, macos.py, windows.py, base.py
  logger.py          battery-log (append one sample)
  dashboard.py       battery-graph (generate rolling snapshot)
  templates/dashboard.html   offline Canvas dashboard template
  explore.py         battery-explore (interactive historical explorer)
  installer.py       setup/scan/uninstall planning & apply
  cli.py             battery-thermal-log command
bin/                 repo-local launchers (same names as installed commands)
examples/sample.csv  synthetic 24h demo dataset
tests/               unittest suite
docs/                dashboard screenshots
```

</details>

## Roadmap and contributing

Contributions and hardware reports are welcome, especially:
- Testing the macOS and Windows providers/schedulers on real hardware and improving optional sensor support (SMC helpers, LibreHardwareMonitor setup/docs, smartctl).
- Vendor fan/temperature label heuristics for more Linux laptops.
- Packaging (pip/PyPI, distro packages, Homebrew) while keeping the zero-dependency installer path.

## License

MIT — see [LICENSE](LICENSE).
