# KnulliROM-Agent

> **Disclaimer - educational and research use only.** KnulliROM-Agent is an independent research and educational project. It is **not** a ROM repository or a piracy tool, and its authors and contributors do **not** support, encourage, condone or facilitate software piracy or copyright infringement. The project does not include, host, bundle or distribute ROMs, BIOS or firmware files, product keys or any copyrighted game content. It only automates searching, verifying and downloading files that the user explicitly selects from publicly accessible sources such as Internet Archive. **You are solely responsible** for ensuring that you have the legal right to download, store and use any content in your jurisdiction; use the software only with content you legally own or that is lawfully distributed (for example homebrew, public-domain software or authorized freeware). See [Legal notice and attribution](#legal-notice-and-attribution).

KnulliROM-Agent is a lightweight agent for the Anbernic RG40XX-H console running KNULLI (a Batocera fork; ARM64, 1 GB RAM, 4-inch 640x480 display, WiFi and Bluetooth). On the console, type only the game title - for example `1943` - and press Start: the app searches Internet Archive directly without requiring a verb, shows candidate versions with the ROM system on the right, asks for confirmation, downloads it and saves it to `/userdata/roms/<system>/`. The system dropdown defaults to **All consoles** (up to eight candidates grouped by system) and can be narrowed to Auto detection or any KNULLI system. The terminal UI also accepts natural-language requests from a physical or Bluetooth keyboard, over SSH, or from its own on-screen keyboard driven by the gamepad.

The app ships two interfaces over the same flow:

- **Canvas UI (SDL2, console default).** Launched from **EmulationStation → Tools**, it draws a 640x480 cyberpunk interface with a software canvas and the stock `libSDL2` through Python `ctypes` (no extra packages, no VaixTerm dependency). The home screen is a search-first panel: the title field, a **System: All consoles** dropdown and the minimal **Search**, **History**, **Exit** and **Settings** actions. A static gradient rule sits under the header, and every busy screen animates its progress bar and oscilloscope trace while the worker runs. On launch the canvas opens immediately with an animated loading screen (stage text, large ECG monitor, spinner and comet bar), then checks Internet connectivity and shows an offline warning panel when the console has no network. Candidate ROMs are listed as cards grouped by system; the D-pad moves between versions and the right panel shows the system, region, size, file and target folder of the selected ROM. Face buttons are the primary controls: **East (A)** selects or edits, **South (B)** goes back or deletes, **North (X)** inserts a space, **West (Y)** changes keyboard layers and **Start** searches or sends. The canvas search path is local and deterministic: it works without an API key and does not ask the model to interpret a plain title. It has the app's own 5-layer on-screen keyboard (Letters, Accents, Symbols, Commands/Recents and Exit, with a direct **Exit app** option).
- **Terminal UI (`rich`, SSH/PC).** The original terminal interface keeps working in `vaixterm` or any SSH/PC terminal, including piped input, with the same commands, selection, confirmation and on-screen keyboard driven by the gamepad bytes that VaixTerm sends.

![KnulliROM-Agent candidate selection with the ROM system panel on the right](docs/screenshots/selection.png)

More captures are in [Screenshots](#screenshots).

## Status of this version

- Version `1.0.0`; the interface ships in six languages (English, Spanish, French, German, Italian and Brazilian Portuguese), with automatic detection of the system locale and explicit selection in the settings menu; the app never switches languages automatically.
- The canvas UI has a gamepad-driven **Settings** menu persisted in `settings.json` with ten value rows and six actions (Run diagnostics, Export report, Clear download history, Clear learned words, Discard partial downloads and Restore defaults), six color themes (Cyberpunk by default, Matrix, Amber CRT, Synthwave, Game Boy and Knulli), optional header clock and battery chips (off by default), an idle auto-exit timer (default 5 min, warning in the last 20 s), a redacted diagnostics panel and report export, and a headless `--preview DIR` renderer for the ten canvas screens.
- **Resumable downloads:** partial downloads use a deterministic path in `<state_dir>/tmp` (`<sha256(url + NUL + destination)[:16]>-<filename>` with `.part` and `.meta`). Cancellations and transient failures keep `.part` + `.meta` for a later attempt; integrity and terminal failures delete them. When a valid matching partial exists, the confirmation adds the `resume.available` warning and subtracts the bytes already on disk from the space check; stale partials older than `download.cleanup_max_age_h` (24 h) are cleaned at startup and **Discard partial downloads** removes them on request.
- **History actions:** the canvas **History** panel (and `/history` in the canvas UI) is selectable: Up/Down move, L1/R1 page, and East opens the download again / delete from history / cancel menu. **Delete from history** removes only the `history.json` record (never the ROM file) after confirmation; **Download again** starts the normal download flow for the stored URL, system and metadata (title, filename, size and MD5 expected hash) with the usual confirmation and approval gate. The terminal UI history stays read-only.
- The console launcher opens the fullscreen SDL2 canvas UI; the `rich` terminal UI remains available over SSH and with `--ui tui`.
- Setting `KNULLI_ROM_AGENT_INPUT_LOG=1` appends raw SDL events and resolved actions to `<state_dir>/input.log` (or stderr when the state directory is unavailable or in `--dry-run`); typed characters are logged only as `char`, never as text.
- Downloads use only the Python standard library (`urllib`). No `aria2c` and no `pip` on the console are required.
- Internet Archive search uses quoted field-scoped Lucene queries with `mediatype:software`, platform-aware local preselection from up to `page_size * max_pages` docs, bounded parallel metadata requests using `emulator`/`emulator_ext`/collection/subject/format evidence, and optional No-Intro/Redump DAT metadata cached under `state_dir/dats` for canonical titles, hash verification and naming. The SDL canvas defaults to all-console search: up to eight candidates are split round-robin across systems and grouped by console.
- Web search is out of scope for v1: there is no adapter, no tool and no configuration keys for it.
- The "Verify on device" table records every console check with its real result; `Passed`, `Partial` and `Pending` entries are updated only after running the check on the device.

## Languages

The interface ships in six languages. The tags and endonyms are:

| Tag | Endonym |
|---|---|
| `en` | English |
| `es` | Espa&ntilde;ol |
| `fr` | Français |
| `de` | Deutsch |
| `it` | Italiano |
| `pt-BR` | Português (Brasil) |

- **Initial language (`ui.language: auto`):** the first usable value is taken from `LANGUAGE` (a colon-separated list, first supported entry), then `LC_ALL`, `LC_MESSAGES` and `LANG`. Empty values are skipped; region suffixes such as `fr_CA`, `pt_BR.UTF-8` and `de-AT` resolve to `fr`, `pt-BR` and `de`, and `pt`, `pt_BR` and `pt-PT` all map to `pt-BR`. `C`, `POSIX` and an unset locale fall back to Spanish. The app never switches language automatically while running: the resolved language stays fixed until changed explicitly.
- **Explicit selection:** set `ui.language` in `config.yaml`, pass `--lang TAG` with one of the six tags (`en`, `es`, `fr`, `de`, `it`, `pt-BR`), or open the canvas **Settings → Language** row, which lists `Auto` and the six endonyms, applies the choice immediately and persists it in `settings.json` (the file path is selected with `--settings PATH`). In the terminal UI `/lang` (canonical `/idioma`) accepts the six tags plus `auto`, changes only the current session and is resolved locally.
- **Numbers, sizes, dates and plurals:** `es`, `de`, `it` and `pt-BR` group thousands with a period, `fr` uses a no-break space, and all five non-English languages use a comma as the decimal separator (`en` uses a comma for thousands and a period for decimals); `es` and `it` do not group four-digit numbers. Percentages add a no-break space before `%` in `es`, `fr` and `de`. Byte units keep `KiB`, `MiB`, `GiB` and `TiB`, except French uses `Kio`, `Mio`, `Gio` and `Tio`, with `Mo` for MB. Dates are numeric and short (`12/22/26`, `22/12/26`, `22/12/2026`, `22.12.26`), and the clock is 24-hour except English, which uses 12-hour AM/PM with a no-break space. Plurals use `one`/`other`; `fr` and `pt-BR` treat 0 as singular.
- **Catalogs and translation rules:** every language has its own catalog in `i18n/<tag>.json` with the same keys and named placeholders as `i18n/en.json`; one message is one sentence and never concatenates fragments; templates contain no English words, units or number patterns. Values are NFC with no U+202F or other forbidden spaces, use language-specific quotes and apostrophes (`« … »` with no-break spaces and U+2019 in French, `„…“` in German, `“…”` and U+2019 in Brazilian Portuguese), keep the register of each language (German impersonal/imperative, French `vous`/imperative and never `tu`, Italian `tu`, Brazilian Portuguese `você`, Spanish voseo), and must have a glyph at every font size and stay within their width budgets. Translations are machine first drafts flagged for native review, German and French first; run `python3 scripts/check_i18n.py --require-all` to validate key parity, placeholders, glyph coverage, forbidden characters, NFC, plurals and widths.

## Requirements

- **Python >= 3.10.** The console runs Python 3.12.8. Python 3.10 reaches end of life in October 2026: Python 3.12 or newer is recommended on the device, and CI keeps 3.10, 3.12 and 3.14 until the floor is reviewed when a dependency stops supporting 3.10. The code avoids APIs exclusive to Python 3.11 or newer.
- **Pinned runtime dependencies** (no compiled dependencies; all four are `py3-none-any` wheels):
  - `rich==15.0.0` (with `pygments==2.21.0`, `markdown-it-py==4.4.0` and `mdurl==0.1.2` as pure dependencies).
  - `requirements.txt` and `requirements.lock` are the source of truth for versions, URLs and SHA256 hashes. `markdown-it-py` 4.4.0 sets the Python 3.10 minimum.
- **On the device:** KNULLI with stock `libSDL2` (used through `ctypes` by the canvas UI) and VaixTerm (terminal UI), `unzip`, `7z`/`7zr`, `curl`, `wget`, `rsync`, `sha256sum`, `fbgrab` and `python3` (3.12.8 on the verified console). There is no `pip`, `pytest`, system `rich` or `aria2c`. The app is installed with its own pip-free bootstrap.
- **On the host for PC-side installation:** `bash`, `python3`, `rsync` and `ssh` (with SSH enabled on KNULLI).
- **On the host for development and tests:** Python 3.10, 3.12 or 3.14, `pytest==9.2.0` and, optionally, `PyYAML==6.0.2` only as a test oracle (the environment marker excludes it on Python 3.14). See "Development and tests".

## Installation

Installation is handled by `scripts/install_knulli.sh`, which copies the code to `/userdata/knulli-rom-agent`, runs the pip-free bootstrap (`scripts/bootstrap.sh` -> `scripts/fetch_wheels.py`), creates the launcher and menu icon in Tools or Ports, updates `gamelist.xml` and restarts EmulationStation. State, logs and temporary files live separately in `/userdata/system/knulli-rom-agent`.

### From a PC (recommended)

Requirements: SSH enabled on KNULLI and `rsync` on the PC. The installer defaults to `--host ""` (local mode against the destination filesystem); for a remote install pass `--host root@knulli` or set `KNULLI_HOST=root@knulli` in the environment. The default KNULLI SSH password is `linux`; change it before exposing the console to a network.

```sh
# Preview first, without writing anything:
sh scripts/install_knulli.sh --host root@knulli --dry-run

# Real install or upgrade over SSH/rsync (replace the host with the console IP):
sh scripts/install_knulli.sh --host root@192.168.174.147

# Optional: also install a local .env (for example with the MiniMax key) on the console:
sh scripts/install_knulli.sh --host root@192.168.174.147 --env-file .env
```

The installer defaults to the Tools menu (`/userdata/roms/tools`) when EmulationStation accepts `.sh` scripts there, so **KnulliROM-Agent** appears in **Tools** with its icon and description. It installs `images/knulli-rom-agent.png` next to the launcher and writes `<image>./images/knulli-rom-agent.png</image>` in the Tools `gamelist.xml`, preserving all other entries. If the console only accepts scripts in Ports, the same launcher and icon are installed there instead.

`--env-file` is optional: the installer never copies `.env` automatically. On the console `/userdata` is exFAT and shared over SMB, so a `.env` file there is readable from the network; prefer exporting `ANTHROPIC_API_KEY` in the console shell or remove the secret from the share when not needed.

### Directly over SSH on the console

If you prefer to work from an SSH session on the console itself, copy the project to a temporary directory under `/userdata` (for example with `scp` or with `rsync --recursive --times --whole-file --no-perms --no-owner --no-group`) and run the installer in local mode:

```sh
# On the PC:
rsync --recursive --times --whole-file --no-perms --no-owner --no-group \
  ./ root@knulli:/userdata/knulli-rom-agent-src/

# Over SSH on the console:
ssh root@knulli
sh /userdata/knulli-rom-agent-src/scripts/install_knulli.sh \
  --target /userdata/knulli-rom-agent \
  --state-dir /userdata/system/knulli-rom-agent
```

The installer excludes `tests`, `docs`, `PROMPT.md`, `plan.md`, `plan-gap-analysis.md`, `vendor`, `.env` and `config.yaml` from the copy and never touches `/userdata/roms` or `/userdata/bios`. Synchronization uses `rsync --recursive --times --whole-file --no-perms --no-owner --no-group --delete` (the three `--no-*` options are mandatory on exFAT). If `$target/config.yaml` already exists it is kept intact and the new one is copied as `$target/config.yaml.new`; if it does not exist, the project's file is copied. Existing `config.yaml` files keep their own values, so after upgrading from a build that had `ui.max_results: 3`, change it to `8` (or compare with `config.yaml.new`) to show up to eight candidates; the code default for a missing key is already 8.

### Installer options

The installer and the bootstrap have their own options; these are not `main.py` flags.

| `scripts/install_knulli.sh` option | Default | Effect |
|---|---|---|
| `--host HOST` | `""` (`KNULLI_HOST`) | Empty or absent: local mode on the filesystem. With a value (for example `root@knulli`): prefixes `ssh`/`rsync` with `HOST:`. |
| `--target DIR` | `/userdata/knulli-rom-agent` | Code installation directory. |
| `--state-dir DIR` | `/userdata/system/knulli-rom-agent` | State, logs and temporary directory; created only on a real run. |
| `--roms-dir DIR` | `/userdata/roms` | ROMs root; used to detect Tools/Ports and never deleted. |
| `--es-systems PATH` | `/usr/share/emulationstation/es_systems.cfg` | Live EmulationStation configuration used to detect the scripts system. |
| `--scripts-dir DIR` | detected | Force the launcher directory (Tools or Ports). |
| `--wheel-dir DIR` | - | Offline mode: bootstrap and `fetch_wheels.py` use only local wheels from that directory, with no network. |
| `--env-file PATH` | - | Optional: explicitly copy a local env file (for example `.env` with `ANTHROPIC_API_KEY`) to `TARGET/.env`; the warning about SMB/exFAT permissions is printed. By default `.env` is never copied. |
| `--skip-bootstrap` | - | Do not run the wheel bootstrap. |
| `--no-launcher` | - | Do not create the launcher, the menu icon or the `gamelist.xml` entry. |
| `--no-restart` | - | Do not restart EmulationStation at the end. |
| `--dry-run` | - | Print actions without copying, writing `config.yaml.new`, updating `gamelist.xml`, creating state or restarting; it may query disk usage with `df`. |

`scripts/bootstrap.sh` accepts the `scripts/fetch_wheels.py` options: `--lock PATH` (default `<project>/requirements.lock`), `--vendor DIR` (default `<project>/vendor`), `--wheel-dir DIR` (offline, no network) and `--force`. It is a POSIX `sh` wrapper that checks for `python3` >= 3.10 and runs `fetch_wheels.py`.

### Online and offline installation (`--wheel-dir`)

- **Online:** `scripts/install_knulli.sh` runs `sh "$target/scripts/bootstrap.sh" --vendor "$target/vendor"` (or the SSH equivalent). `fetch_wheels.py` reads `requirements.lock`, downloads the four `py3-none-any` wheels from `files.pythonhosted.org`, verifies SHA256 before extracting, rejects zip members that are absolute paths, contain `..` or are symlinks, validates that `rich`, `pygments`, `markdown_it` and `mdurl` import in a subprocess, and atomically replaces `vendor/` with a `vendor.old.<pid>` backup. It is idempotent through the `vendor/.wheel-lock.json` marker.
- **Offline:** on a machine with network and `pip`, download the exact wheels to a directory:

  ```sh
  python3 -m pip download --only-binary=:all: --no-deps --requirement requirements.txt --dest wheels/
  ```

  Copy `wheels/` to the PC or console and pass `--wheel-dir` to the installer (or to the bootstrap). With `--wheel-dir`, `fetch_wheels.py` does not use the network: it requires the exact file from each `requirements.lock` entry, verifies SHA256 and fails with a clear message if one is missing. You can also run `scripts/bootstrap.sh --wheel-dir /path/to/wheels` over SSH to repair an installation.

If the bootstrap fails it leaves the previous `vendor/` intact; if an interruption leaves `vendor` missing with a `vendor.old.<pid>` backup, the next run restores the backup before continuing.

### What gets installed and first launch

- Code and `vendor/` in `/userdata/knulli-rom-agent`, including `data/ui_font.bin` (embedded bitmap glyphs for the canvas UI), `data/skills/rom-search/SKILL.md` (bundled search guidance loaded into the agent prompt) and `data/dats.json` (the pinned No-Intro/Redump DAT catalog; the DAT files themselves are fetched on demand into the state directory).
- State in `/userdata/system/knulli-rom-agent`: `history.json`, `user_lexicon.json`, `settings.json` (only the overrides changed in the settings menu), `agent.log`, `agent.log.1`, `agent.log.2`, `agent.lock`, `launch.log`, `input.log` (only when `KNULLI_ROM_AGENT_INPUT_LOG=1`), exported `diagnostics-<UTC>.txt` reports, `tmp/` and the on-demand `dats/` cache (`<system>.dat` files, at most 64 MiB). It is created when a real run starts, not by `--check`, `--dry-run` or `--version`; `dats/` is created only when a mapped system's DAT is first fetched.
- Launcher `KnulliROM-Agent.sh` in `$roms_dir/tools` if `es_systems.cfg` includes Tools (which accepts `.sh`), otherwise in `$roms_dir/ports`; Tools has priority over Ports and, when Tools is chosen, an old Ports launcher (and old Ports icon) is removed to avoid a duplicate entry.
- Menu icon `images/knulli-rom-agent.png` next to the launcher. The source icon is `data/knulli-rom-agent.png` (640x480 PNG, KNULLI/Anbernic RG40XX-H style); the installer copies it atomically and adds `<image>./images/knulli-rom-agent.png</image>` plus an English description to the `gamelist.xml` entry. Other entries and their metadata are preserved; the update is atomic.
- `gamelist.xml` entry for `KnulliROM-Agent` in the detected scripts directory; if the entry already exists it is updated in place with the icon and description instead of being duplicated.
- EmulationStation restart with `knulli-es-swissknife --restart` (or `/etc/init.d/S31emulationstation restart`), unless `--no-restart` is given. The restart drops any open ES session.
- If `/userdata` usage is above 90 %, the installer prints a visible warning: the installation still fits because it uses only a few MB, but large downloads may be blocked by the space check.

The generated launcher uses absolute paths and works from any CWD. The default device lines are below (the installer substitutes `APP_DIR` and `STATE_DIR` from `--target` and `--state-dir`):

```bash
#!/bin/bash
# KnulliROM-Agent launcher. EmulationStation runs it with /bin/bash.
# Runs the fullscreen SDL2 canvas interface with the gamepad.
# Use absolute paths only; the app must work from any CWD.
APP_DIR=/userdata/knulli-rom-agent
STATE_DIR=/userdata/system/knulli-rom-agent
LOG="$STATE_DIR/launch.log"
mkdir -p "$STATE_DIR/tmp"
if [ ! -d "$APP_DIR/vendor/rich" ]; then
  # Pre-seed fallback: bootstrap again if vendor/ is missing or incomplete.
  /bin/bash "$APP_DIR/scripts/bootstrap.sh" >>"$LOG" 2>&1 || exit 1
fi
cd "$APP_DIR" || exit 1
export HOME="${HOME:-/userdata/system}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/var/run}"
exec python3 "$APP_DIR/main.py" --ui sdl >>"$LOG" 2>&1
```

The launcher changes to `$APP_DIR`, prepares `HOME`/`XDG_RUNTIME_DIR`, and runs `python3 "$APP_DIR/main.py" --ui sdl` directly (no VaixTerm needed on the console). Its stdout/stderr, including any SDL2 startup error, are appended to `<state_dir>/launch.log`; the app writes its own log to `<state_dir>/agent.log`. The launcher uses absolute paths, needs no execute bit because ES runs it with `/bin/bash`, and passes no VaixTerm keyboard options.

**First launch:** in EmulationStation open **Tools** (or **Ports** if that is the detected scripts system), find **KnulliROM-Agent** with its icon and press East (A). The fullscreen canvas interface opens directly on the 640x480 display. If the launcher or icon does not appear, restart EmulationStation with `knulli-es-swissknife --restart` (or `/etc/init.d/S31emulationstation restart`) so it rereads `gamelist.xml`. As an SSH fallback, from any directory:

```sh
python3 /userdata/knulli-rom-agent/main.py --ui tui
```

**If startup fails, inspect these logs:**

- `/userdata/system/logs/es_launch_stdout.log` and `/userdata/system/logs/es_launch_stderr.log` (EmulationStation's capture of the launcher).
- `/userdata/system/knulli-rom-agent/launch.log` (launcher and bootstrap diagnostics).
- `/userdata/system/knulli-rom-agent/agent.log` (app log, with rotation and redaction; see "Logging and redaction").
- `/userdata/system/knulli-rom-agent/agent.log.1` and `agent.log.2` (rotated backups).

## SSH, physical keyboard and piped input

```sh
ssh root@KNULLI        # default password: linux (change it)
python3 /userdata/knulli-rom-agent/main.py --check
python3 /userdata/knulli-rom-agent/main.py --ui tui
```

The terminal UI is selected automatically when stdin is not interactive (pipes) or there is no display (`--ui auto`, the default); `--ui tui` forces it over SSH. Over SSH or with a physical/Bluetooth keyboard you get full UTF-8 text, Enter, Tab, Esc and Ctrl+C. The app never calls `input()` or performs blocking reads without a timeout; the main thread owns the terminal, configures `termios` (no echo, no canonical mode and no `ISIG`, so Ctrl+C arrives as byte `0x03` and decodes as the `ctrl_c` key) and restores it in a `finally` path, including `SIGTERM`, `SIGHUP` and error exits. Resizes (`SIGWINCH`) are handled through a self-pipe and trigger a redraw at the real size.

If `stdin` is not a TTY (for example a pipe), `termios` and signals are left untouched: bytes are read with the same decoder until EOF, EOF finishes the active operation and the app exits with 0. There is no extra script flag; for example:

```sh
TMP=$(mktemp -d)
printf '/help\n/space\n/exit\n' | python3 /userdata/knulli-rom-agent/main.py \
  --dry-run --lang en \
  --roms-root "$TMP/roms" --state-dir "$TMP/state"
```

That command exits with 0 and creates neither `$TMP/roms` nor `$TMP/state` nor any file under `$TMP`. The app works from any CWD: every resource path is derived from the project root.

## Gamepad use: canvas UI and terminal UI

### Canvas UI controls (console default)

The canvas UI opens fullscreen from **EmulationStation → Tools** (`--ui sdl`) and reads the gamepad directly through SDL2, so it does not depend on VaixTerm key translation or VaixTerm's on-screen keyboard. On-screen button badges and help descriptions use the printed KNULLI letters: **A** (East), **B** (South), **X** (North) and **Y** (West); the table below keeps both names. The canvas UI has its own 5-layer on-screen keyboard (Letters, Accents, Symbols, Commands/Recents and Exit) driven with the face buttons:

| Control | Action in the canvas UI |
|---|---|
| D-pad | Move focus on the home screen between the title field, the system row and the actions, navigate the system dropdown, move between candidate versions, keyboard keys, list rows, settings rows, the history panel and its action menu, and scroll read-only panels (help and diagnostics). |
| East (A) | Primary action: edit the title field, open the system dropdown, activate the focused action (Search, History, Exit or Settings), type the highlighted key, choose the highlighted version, confirm the download, flip a settings toggle, open a settings dropdown, start a settings action, open the history action menu, activate the highlighted history action or history confirmation button, close an info panel, or cancel a busy operation (including diagnostics and report export). |
| South (B) | Back, delete or cancel: delete the last typed character, close the keyboard when the text is empty, step back from the full system list, cancel a selection, return from confirmation to the candidate list, cancel a busy operation, close the history action menu, cancel a history deletion or close the history panel, close the settings menu or a settings dropdown, or clear the title field. |
| North (X) | Insert a space in the on-screen keyboard. |
| West (Y) | Cycle the 5 keyboard layers in order: **Letters**, **Accents**, **Symbols**, **Commands/Recents** and **Exit**. |
| Start | Search the typed title with the selected system; inside the keyboard, send the typed text; on an empty title field it opens the keyboard. In selection/confirmation it activates the highlighted choice. |
| Select | Open the **System** dropdown on the home screen. Inside the on-screen keyboard, jump directly to the **Commands/Recents** layer. |
| L1 / R1 | Page through the system dropdown, candidate versions, settings rows (by eight rows, sixteen rows in total), history rows, help panels, diagnostics panel and transcript. Inside the on-screen keyboard, L1 goes to the previous layer and R1 to the next one. |
| Settings action | **East (A)** on the home **Settings** action opens the settings screen with ten value rows and six actions (Run diagnostics, Export report, Clear download history, Clear learned words, Discard partial downloads and Restore defaults). **D-pad** Up/Down moves between rows (clamped, no wrap), **Left/Right** changes the focused value, **East (A)** flips a toggle, opens the dropdown of a choice or starts an action, **South (B)** closes the settings screen or an open dropdown, and **L1/R1** page by eight rows. Destructive actions ask for confirmation with **Cancel** focused; diagnostics and report export run on a busy screen that can be cancelled; the status line reports the result. |
| Physical/Bluetooth keyboard | Printable characters go straight into the title field; Enter searches or confirms, Esc/Backspace goes back, Tab changes keyboard layers, arrows move focus, PageUp/PageDown page the settings rows, Ctrl+C clears or cancels. Closing the window quits. |

- **Search-first home:** the title field is focused first. Type a title such as `1943` and press **Start** (or move down and use the **Search** action). No verb such as "search" or "download" is required, and a numeric title is treated as a game title when no candidates are pending. Pasting an `http(s)` URL in the same field keeps the direct-URL flow with provenance and confirmation.
- **System dropdown:** **Select** (or **East (A)** on the System row) opens a dropdown with **All consoles** at the top (the default scope), **Auto (detect from title)** next, common systems grouped as **Arcade** (FBNeo, MAME) and **Consoles** (NES, SNES, Game Boy, GBA, N64, Mega Drive, Sega CD, Dreamcast, PlayStation, PSP, Neo Geo), and **Browse all systems...** at the bottom for the full catalog. **All consoles** searches Internet Archive once across every system and splits the up to eight results round-robin across the consoles found (`commando`, for example, returns FBNeo, C64, Amiga and other compatible groups). **Auto** resolves confident titles to one system (`1943` -> FBNeo, `Super Mario World` -> SNES); ambiguous or unknown titles open the suggestion dropdown and continue the search after the choice. A manual choice from the home dropdown is shown on the System row and overrides detection and the all-console scope for following searches until changed back or the session is cleared. Pasting a URL while All consoles is selected still resolves a concrete system before asking for confirmation.
- **Minimal actions:** D-pad Down moves from the title field to System, then Search, History, Exit and Settings (Left/Right moves across the action row). **Search** submits the title, **History** opens the selectable download-history panel, **Exit** closes the app cleanly and **Settings** opens the settings menu described below.
- **History actions:** the home **History** action and `/history` open the selectable download-history panel in the canvas UI (newest first, up to 20 entries). **D-pad** Up/Down moves the highlighted row and **L1/R1** pages; a detail block shows the selected entry's title, system, size, localized date and path. **East (A)** opens a small history action menu with **Download again** (`history.action_redownload`), **Delete from history** (`history.action_delete`) and **Cancel** (`history.action_cancel`); **South (B)** closes the menu or the panel. **Delete from history** asks `history.confirm_delete` (`Delete this entry from the history?`) with **Cancel** focused, removes only that record from `history.json` (never the ROM file) and reports `history.done_delete` (`Entry deleted.`). **Download again** closes the panel and starts the normal download flow for the recorded URL and system, reusing the stored title, filename, size and MD5 expected hash when present: the URL is registered for the turn, the usual confirmation, collision handling and approval gate still apply, and a cancelled confirmation records nothing. An entry without a usable URL or downloadable system shows `history.error_redownload` (`This entry cannot be downloaded again.`). The terminal UI history stays read-only.
- **Language and accents:** the settings **Language** row lists `Auto` plus the six interface languages (English, Spanish, French, German, Italian and Brazilian Portuguese); the on-screen keyboard **Accents** layer is the fixed pan-European set of 26 glyphs in 7 columns and does not depend on the interface language.
- **Candidate selection:** after a search, the canvas shows candidate versions as a vertical list (up to `ui.max_results`, default 8, range 1 to 8; 5 cards are visible and more scroll). When results span multiple systems the cards are grouped in console order with a sticky console rail above the list (`{system} · {position} of {total}`) and each card repeats its console short name; single-system results keep the plain list, and the terminal UI renders the same groups as non-selectable section headers. Move with the D-pad up and down; **the right panel always shows the system of the selected ROM** with its code, full name, region, size, file, target folder and source, and a signal beam links the selected card to the system panel. When the candidate hash matches a cached No-Intro/Redump DAT entry, the card shows the canonical title with the localized **DAT verified** badge, the right panel shows the badge and canonical filename, and a verified single-ROM file is saved with the canonical DAT filename. **East (A)** picks the version and opens confirmation; **South (B)** returns to the prompt. Cancelling confirmation with **South (B)** returns to the same candidate list without repeating the search and keeps the previously selected version highlighted, so another version can be chosen or the same one reconfirmed.
- **Confirmation:** shows title, system, region, size, file, source, destination, free space, remaining space and warnings (large file, missing BIOS, disk above 90 %, collisions, and a localized **Already in library** notice when another region or revision of the same game is already in the destination system folder; disc numbers are kept distinct). When a valid matching partial exists, the confirmation adds the localized `resume.available` warning (`A partial download exists ({percent}). It will be resumed.`) and the space check subtracts bytes already on disk. **East (A)** confirms and **South (B)** cancels; cancelling returns to the candidate list without repeating the search (or to the prompt when the confirmation came from a direct URL). Every download needs this explicit confirmation and nothing is confirmed automatically.
- **Startup loading and connectivity check:** the SDL2 window opens early and renders a localized animated loading screen (first frame under 1 s after the launcher starts) while a startup worker loads systems, cleans stale files and prepares the search tools; the main thread keeps the splash animation moving continuously during initialization. Startup skips `rich` imports, loads the compact `KRF2` font metrics lazily, defers the preflight/`urllib` imports to `--check`, opens the window with video only before enabling joystick input, and only stats stale staging/backup entries instead of every ROM file. At load, an HTTPS probe of `archive.org` runs while the screen animates; if there is no Internet connection the canvas opens a warning panel ("No Internet connection", "Without a connection the app will not be able to search for or download ROMs") and adds a persistent transcript warning (the terminal UI prints the same warning), so the user knows searches and downloads will fail until WiFi returns.
- **Searching feedback:** while a direct search runs, the canvas shows the busy panel with the localized **Searching...** title, an indeterminate comet sweeping across the segmented bar that switches to a percentage and filled bar as metadata items complete, and a moving oscilloscope trace; the terminal UI shows the percentage on its progress line. **South (B)** or **East (A)** cancels the worker.
- **Download progress:** a neon segmented bar shows the percentage, received/total bytes, speed and remaining time while the operation runs; its filled segments carry a moving sheen and a pulsing leading edge, and the oscilloscope trace keeps moving between throttled progress updates. **South (B)** or **East (A)** cancels the worker and returns to the prompt; cancelling a download keeps its `.part` + `.meta` for a later resume, while cancelling during extraction removes staging files.
- **Resumable downloads:** `partial_base_path` stores each download under `<temp_dir>/<sha256(url + NUL + destination)[:16]>-<filename>` with data in `.part` and a `.meta` sidecar. A later attempt sends `Range: bytes=<offset>-` and `If-Range` only for a strong `ETag` (a weak `W/` ETag is never sent) or `Last-Modified` when no `ETag` was recorded; a 206 with the matching response validator appends, a mismatched or missing validator or a stored weak ETag discards the partial and restarts from zero once, a 200 restarts from zero and resets the stored validator, or a coherent 416 is accepted when the bytes on disk already match the total. Cancellations and transient failures (network/timeout, HTTP 408/429/500/502/503/504 after retries, incomplete body, stall) keep `.part` and `.meta`; terminal and integrity failures (blocked host, 401/403/404/410, incoherent 416, bad magic, checksum mismatch after the one restart, size mismatch, empty file, too large) delete them. `--dry-run` never creates, modifies or deletes partials.
- **Read-only panels:** `/help`, `/systems` and `/space` open scrollable read-only panels in the canvas; the D-pad scrolls them, L1/R1 page and **South (B)** closes them. The home **History** action and `/history` open the selectable history panel instead.
- **Exiting:** from the home screen move focus to **Exit** and press **East (A)**, or open the on-screen keyboard with **East (A)**, go to the **Exit** layer (from Letters, **L1** jumps directly there; **Y** or **R1** cycle forward) and choose **Exit app** with **East (A)**. The old command path (**Select** inside the keyboard -> Commands/Recents -> Exit -> Start) also works. On the console the launcher and app exit back to EmulationStation; on a PC, closing the window also quits.
- **Header chips:** the header can show a clock chip (`HH:mm`; English uses 12-hour with AM/PM) and a battery chip (percent and icon). Both are off by default and enabled in **Settings -> Show clock** and **Show battery**. The battery is read at most every 30 s from `/sys/class/power_supply` entries whose `type` is `Battery`; colors are lime while charging, red at 15 % or less, amber at 30 % or less and the text color otherwise. A missing or malformed power supply hides the battery chip without errors. Chips are drawn right to left (language, disk, clock, battery) and hidden when they would collide with the tagline; chips that are switched off are not sampled.
- **Idle exit:** **Settings -> Idle exit** offers Never (0), 1 min, 5 min, 10 min and 30 min; the default is 5 min. The timer runs only in the SDL canvas UI, only while the app is not busy and the startup splash has finished; any input resets it. During the last 20 s a banner shows `Exiting in {seconds} s. Press any button to stay.` and the frame redraws only when the shown second changes; at zero the app exits through the normal teardown. The terminal UI has no idle exit.
- **Windowed mode on a PC:** pass `--windowed` (for example `python3 main.py --windowed`, or `python3 main.py --ui sdl --windowed` when stdin is not interactive) to open a 640x480 window instead of fullscreen, the same way ROMs Dashboard does. `KNULLI_ROM_AGENT_WINDOWED=1` sets the same mode from the environment. The flag is ignored by the terminal UI. When no explicit `--state-dir`/`--roms-root` is given on a PC where the KNULLI `/userdata` paths are not writable, the app falls back to `$XDG_STATE_HOME/knulli-rom-agent` (default `~/.local/state/knulli-rom-agent`) and `$XDG_DATA_HOME/knulli-rom-agent/roms` (default `~/.local/share/knulli-rom-agent/roms`); on the console `/userdata` stays authoritative.

### Terminal UI gamepad keys (VaixTerm)

The terminal UI (`--ui tui`, or `auto` over SSH and pipes) maps the bytes sent by `vaixterm` when its on-screen keyboard (OSK) is closed. VaixTerm's keyboard must not be used.

| Position / KNULLI label | Byte sent | Use in the terminal UI |
|---|---|---|
| D-pad | Arrows (`ESC [ A/B/C/D`) | Move highlight, selection cursor, confirmation focus and keyboard cells; Up/Down in suggestions and history. |
| Start | Enter (CR) | Send input; on an empty line open the app keyboard; accept a selection, confirmation or keyboard cell. |
| Select | Tab | Accept the highlighted suggestion, open the keyboard in selection mode with an empty buffer, cycle the 5 keyboard layers and cancel in confirmation and during a busy operation. |
| East (A) | `0x7f` (DEL, Backspace) | Delete the character before the cursor in the input; cancel during a busy operation. Does nothing in confirmation. |
| North (X) | Space | Insert a space; it is not a confirm button in confirmation. |
| South (B) | Nothing | Does nothing in any state. |
| West (Y) | Unused | The terminal UI does not depend on West (Y). |
| L1 / R1 | Scroll | Scroll the view. |

No gamepad button sends Esc or Ctrl+C in the terminal UI. Those keys arrive only from a physical/Bluetooth keyboard or SSH and are documented for each state.

### The 5-layer on-screen keyboard

Both interfaces share the same 5-layer on-screen keyboard. On an empty prompt in the canvas UI, East (A) or Start opens it; inside, **East (A) types or activates the highlighted cell**, **South (B)** deletes (and closes the keyboard when the text is empty), **North (X)** inserts a space, **West (Y)** cycles the 5 layers and **Start** sends the text. In the terminal UI, Start (CR) opens the keyboard on an empty prompt and types the highlighted cell; East (A) deletes, North (X) inserts a space, Select cycles layers and Start sends the text. With active suggestions in the terminal UI, the D-pad moves the highlight and Tab/Select accepts the highlighted suggestion.

- The D-pad moves the highlight over the grid and stops at the edges (it does not wrap).
- The 5 layers in order are **Letters**, **Accents**, **Symbols**, **Commands/Recents** and **Exit**. West (Y) cycles them in the canvas UI and Select in the terminal UI; inside the canvas keyboard, Select jumps directly to Commands/Recents (on the home screen Select opens the system dropdown), and Shift+Tab (physical keyboard) cycles in reverse in the terminal UI.
- **Enter and Space:** the Letters, Accents and Symbols layers include a wide on-screen **Space** bar next to **Enter** and **Close keyboard**; Enter sends the typed text and closes the keyboard exactly like Start (with empty text it does nothing and keeps the keyboard open), Space inserts a space and keeps the keyboard open, and North (X) also inserts a space. In the letters layer, Space, Enter and Close keyboard share a wide action row below the three letter rows.

- **Letters:** QWERTY layout in lowercase, with three staggered rows: `q w e r t y u i o p`, `a s d f g h j k l` and `z x c v b n m` (search is case-insensitive).
- **Accents:** the pan-European 26-glyph set in a 7-column grid: `a-acute a-grave a-circumflex a-diaeresis a-tilde c-cedilla e-acute e-grave e-circumflex e-diaeresis i-acute i-grave i-circumflex i-diaeresis n-tilde o-acute o-grave o-circumflex o-diaeresis o-tilde u-acute u-grave u-circumflex u-diaeresis sharp-s oe-ligature` (shared by every interface language; it does not switch with the interface language).
- **Symbols:** digits and useful signs for names, regions and URLs: `0-9 - _ . / : ( ) [ ] + ' "`.
- **Commands/Recents:** quick commands (`/help`, `/systems`, `/history`, `/cancel`, `/clear`, `/lang`, `/space`, `/exit`; the rendered names follow the active interface language from `data/commands.json`, so Spanish includes `/ayuda`, `/sistemas`, `/historial`, `/cancelar`, `/limpiar`, `/idioma`, `/espacio` and `/salir`) and up to 8 recent titles from download history (`history.json`, newest first, deduplicated by `casefold`). Cells insert their text into the input and do not execute themselves; send them with Start.
- **Exit:** the Exit layer contains three cells: **Close keyboard**, **Exit app** and **Cancel**. **Close keyboard** keeps the text and closes the keyboard without sending, **Exit app** closes the application cleanly (releasing the window/lock and returning to EmulationStation or the terminal), and **Cancel** discards the text and closes the keyboard without sending. The layer leaves **Close keyboard** highlighted so a single East (A) or Start exits the keyboard; press Down once to highlight **Exit app**. Every typing layer also includes a **Close keyboard** cell to leave the keyboard with the D-pad.
- **Esc** (physical keyboard or SSH) closes the keyboard keeping the text.
- **L1 / R1** cycle the layers in the canvas UI: L1 moves backward (from Letters it wraps directly to Exit) and R1 moves forward through Letters, Accents, Symbols, Commands/Recents and Exit, wrapping around at both ends. West (Y) and Select still work as shortcuts.
- The terminal grid fits in 60 columns and 20 rows together with the transcript and help line; on short heights it paginates with a `pos/total` indicator. The target geometry is 64x28 (`-s 14`), the supported minimum is 60x20 and it degrades down to 40x12. The canvas UI uses the QWERTY rows above plus Enter/Close action buttons, a 7-column accents grid, a 6-column symbols grid and a scrollable list for commands and recents.

### Terminal UI selection, confirmation and busy operations

- **Selection of results or system:** the D-pad moves the highlight; Start picks the highlighted item and opens confirmation; Tab/Select with an empty buffer opens the app keyboard; Esc (keyboard/SSH only) cancels the selection and returns to the prompt. Numbers do not need to be typed: natural-language text (ordinals, regions, size, for example the Spanish keywords in `data/keywords.json`) is resolved locally by the selector rules.
- **Confirmation:** the D-pad moves focus between **Confirm** and **Cancel**; Start activates the highlighted button. It is cancelled with **Esc** (physical keyboard or SSH) or **Select** (gamepad) - never with East (A) - and also with a cancel word from `data/keywords.json`. **East (A)** and **South (B)** do nothing in confirmation. Typed confirm/cancel words come from `data/keywords.json` and are resolved locally without calling the model.
- **Long-running operation** (model call, search, download or extraction): there is no keyboard or selection. **East (A)** and **Select** cancel; with a physical keyboard or SSH, **Esc** and **Ctrl+C** also cancel; **South (B)** does nothing. Cancellation requests the worker to stop, keeps download `.part` + `.meta` for resume, removes extraction staging, rolls back moves and pending state and returns to the prompt. If the worker does not finish within the grace period, the UI reports it and stays busy; `/exit` attempts a bounded close and exits with code 1 after restoring the terminal.

## Settings menu

The canvas home screen has four actions in this order: **Search**, **History**, **Exit** and **Settings**. **Settings** comes after **Exit** so every existing input sequence keeps its meaning. The terminal UI has no settings menu and keeps its commands.

The settings screen opens from the **Settings** action and shows 16 rows in this order: ten value rows followed by six actions. Eight rows are visible at a time and the list scrolls with the focused row; **L1/R1** page by eight rows.

| Row | Kind | Values and effect |
|---|---|---|
| Language | choice | `Auto` or any of the six interface languages (English, Spanish, French, German, Italian and Brazilian Portuguese); applied immediately. |
| Theme | choice | One of the six themes below; applied immediately. |
| Results per search | stepper | 1 to 8 candidates, clamped at both ends. |
| Preferred region | choice | Canonical region name placed first in `ui.preferred_regions`. |
| Autocomplete | toggle | `ON` or `OFF`; enables or disables the input predictor. |
| DAT verification | toggle | `ON` or `OFF`; enables or disables No-Intro/Redump DAT metadata and drops cached indexes. |
| Large file warning | choice | Localized size limit from 128 MB to 8192 MB. |
| Show battery | toggle | `ON` or `OFF`; shows or hides the header battery chip. Off by default. |
| Show clock | toggle | `ON` or `OFF`; shows or hides the header clock chip. Off by default. |
| Idle exit | choice | `Never` (0), 1 min, 5 min, 10 min or 30 min; default 5 min; SDL canvas UI only. |
| Run diagnostics | action | Runs the self-test checks off the UI thread and opens the scrollable diagnostics panel; a busy screen can be cancelled. |
| Export report | action | Writes a redacted report to `<state_dir>/diagnostics-<UTC>.txt` off the UI thread; a busy screen can be cancelled and the status line reports the file name or `settings.report_cancelled` when cancelled. |
| Clear download history | action | After confirmation, clears the records in `history.json`; never deletes ROM files. |
| Clear learned words | action | After confirmation, removes the entries in `user_lexicon.json`. |
| Discard partial downloads | action | After confirmation (`settings.confirm_discard`: `Discard all partial downloads?`), removes every regular `*.part` and `*.meta` partial download in the temporary directory and reports `settings.done_discard` (`Partial downloads discarded.`); never deletes ROM files. |
| Restore defaults | action | Clears the `settings.json` overrides and re-applies the `config.yaml` values and code defaults, plus any CLI flags (`--theme`, `--lang`, `--color`, `--no-predictor`) for the current run. |

Controls:

- **D-pad** Up/Down moves between rows (clamped, no wrap).
- **Left/Right** changes the focused value.
- **East (A)** flips a toggle, opens the dropdown of a choice or starts an action.
- **South (B)** closes the settings screen or an open dropdown.
- **L1/R1** pages by eight rows (there are 16 rows and eight are visible at a time).
- Destructive actions (Clear download history, Clear learned words, Discard partial downloads and Restore defaults) ask for confirmation; it opens with **Cancel** focused by default, Left/Right/Up/Down move between **Cancel** and **Confirm**, **East (A)** activates the focused button and **South (B)** cancels.
- The physical keyboard uses arrows, Enter, Backspace/Esc and PageUp/PageDown.

Changes apply immediately and are saved to `settings.json` as soon as they are made. Only keys changed in the menu are stored; a save error keeps the value in memory and shows the error on the status line. Action results (report saved or cancelled, cleared history or learned words, discarded partial downloads, restored defaults or a failed action) are also shown on the status line. Restoring defaults clears every `settings.json` override and removes the settings file, re-applying the `config.yaml` values and code defaults, plus any CLI flags (`--theme`, `--lang`, `--color`, `--no-predictor`) for the current run; CLI flags are one-run overrides and are kept.

**Header chips:** **Show clock** and **Show battery** are off by default. The clock chip shows `HH:mm` in 24-hour time except English, which uses 12-hour AM/PM; it is redrawn only when its text changes. The battery chip shows the percent and an icon: lime while charging, red at 15 % or less, amber at 30 % or less and the normal text color otherwise. The battery is read at most every 30 s from `/sys/class/power_supply` entries whose `type` is `Battery`; if the directory is missing or an entry is malformed, the chip is hidden and nothing fails. Chips are drawn right to left (language, disk, clock, battery); a chip is hidden when it would collide with the tagline, and chips that are switched off are not sampled.

**Idle exit:** the choices are `Never` (0), 1 min, 5 min, 10 min and 30 min; the default is 5 min. The timer runs only in the SDL canvas UI, only while the app is not busy and the startup splash has finished, and any input resets it. During the last 20 s a banner shows `Exiting in {seconds} s. Press any button to stay.` and the frame redraws only when the shown second changes; at zero the app exits through the normal teardown. The terminal UI has no idle exit.

**Diagnostics and report:** **Run diagnostics** runs the self-test off the UI thread and opens a scrollable panel with one row per check: Python version, state/ROMs/temporary directories, free space, Internet Archive connectivity, model API host, API key presence and source (never the value), external tools, frequency dictionaries, language, battery, partial downloads, settings file and theme contrast. Each row shows OK, Warning or Failed with a localized detail; **East (A)**, **South (B)**, **Select**, **Start** and **Ctrl+C** cancel the job and the status line shows `Diagnostics cancelled.`. **Export report** runs the same checks off the UI thread and atomically writes a plain-text report to `<state_dir>/diagnostics-<UTC>.txt`, showing the file name on the status line. The report contains versions, platform, the effective configuration from a fixed allowlist with secrets redacted (the API key is `***REDACTED***`), the API key presence and source (never the value), the settings file source (`defaults` or the settings file), the check results, the battery snapshot and the last 200 log lines; it has no per-value provenance for every key, is capped at 256 KiB and never contains the API key or other secrets. Cancelling the export shows `settings.report_cancelled` (`Report export cancelled.`). In read-only modes (`--dry-run` and `--no-settings`), all six settings actions (including diagnostics and export report) are refused with `settings.status_read_only_action`.

**Maintenance actions:** **Clear download history** clears the records in `history.json` and never deletes ROM files. **Clear learned words** removes the entries in `user_lexicon.json`. **Discard partial downloads** removes every regular `*.part` and `*.meta` partial download in the temporary directory, never ROM files. All three ask for confirmation with **Cancel** focused before changing anything, and report the result on the status line.

**Persistence and precedence:** the settings file path is resolved in this order: `--settings PATH`, then the `KNULLI_ROM_AGENT_SETTINGS` environment variable, then `<state_dir>/settings.json`. The app never writes `config.yaml`. Effective values follow the chain `defaults < config.yaml < settings.json < CLI flags` (`--lang`, `--color`, `--no-predictor` and `--theme`). The four CLI flags are one-run overrides and are never written to `settings.json`; a menu change in the same session persists, but the next run with the same flag still shows the flag value.

**Read-only modes:** `--dry-run` and `--no-settings` never write, create or quarantine files. The menu still opens and changes stay in memory; the status line reports read-only mode as soon as the menu opens and all six settings actions (including diagnostics and export report) are refused with `settings.status_read_only_action`. `--settings` only selects the file path; `--no-settings` skips loading and saving the settings file entirely.

## Themes

The canvas UI ships six color themes in selector order:

1. **Cyberpunk** (`cyberpunk`, default)
2. **Matrix** (`matrix`)
3. **Amber CRT** (`amber_crt`)
4. **Synthwave** (`synthwave`)
5. **Game Boy** (`game_boy`)
6. **Knulli** (`knulli`)

Theme names are not translated. A theme change selected in the settings menu or passed with `--theme NAME` applies immediately to the next frame and redraws the screen; `--theme` affects only that run and is never written to `settings.json`. The default look is Cyberpunk. Theme palettes keep the same role names and do not add `bg_scan`.

## Screenshots

All captures are 640x480 frames rendered by the canvas UI itself and stored in `docs/screenshots/`.

| Home | On-screen keyboard |
|---|---|
| ![Home ready screen](docs/screenshots/home.png) | ![On-screen keyboard](docs/screenshots/keyboard.png) |
| **Candidate selection with system panel** | **Confirmation with warnings** |
| ![Candidate selection](docs/screenshots/selection.png) | ![Confirmation](docs/screenshots/confirm.png) |

![Download progress](docs/screenshots/progress.png)

## CLI flags (`main.py`)

These are the flags of `python3 /userdata/knulli-rom-agent/main.py`; `--help` output is in English.

| Flag | Value | Effect | Errors |
|---|---|---|---|
| `--config PATH` | path | Uses that file instead of `<project>/config.yaml`; a relative path is resolved against the CWD. | Missing, unreadable or not a file: code 2 (also with `--check`). Invalid content: code 1. |
| `--roms-root PATH` | path | Overrides `paths.roms_root`; normalized to an absolute path against the CWD. | Empty or containing control characters: code 2. |
| `--state-dir PATH` | path | Overrides `paths.state_dir`; normalized to an absolute path against the CWD, recalculates `paths.temp_dir` when it was derived and moves the log and lock. | Empty or containing control characters: code 2. If it leaves an explicit `temp_dir` outside the new `state_dir`: configuration error, code 1. |
| `--lang en\|es\|fr\|de\|it\|pt-BR` | enum | Fixes the interface language for the session (disables `auto`). | Invalid value: code 2. |
| `--color auto\|always\|never` | enum | Overrides `ui.color`. | Invalid value: code 2. |
| `--ui auto\|sdl\|tui` | enum | Selects the interface: `sdl` forces the fullscreen SDL2 canvas, `tui` forces the Rich terminal UI, and `auto` (default) uses SDL when a display is available, stdin is an interactive terminal (or `--windowed` is passed) and no text UI dependency is injected; otherwise it uses the terminal UI. The console launcher passes `--ui sdl`. | Invalid value: code 2. If SDL2 cannot open a display or window: localized error on stderr and code 1. |
| `--windowed` | - | Opens the SDL2 canvas interface in a 640x480 window instead of fullscreen, matching ROMs Dashboard's `--windowed` behavior. Under `--ui auto` it implies the SDL canvas when a display is available; ignored by `--ui tui`. `KNULLI_ROM_AGENT_WINDOWED=1` is equivalent. | - |
| `--dry-run` | - | Runs the full flow and the same UI without downloading or writing anything. | - |
| `--no-predictor` | - | Sets `input.predictor` to `false` for the session. | - |
| `--theme NAME` | theme name (`cyberpunk`, `matrix`, `amber_crt`, `synthwave`, `game_boy`, `knulli`) | Applies the selected color theme for this run only; the choice is never written to `settings.json`. | Invalid value: code 2. |
| `--settings PATH` | path | Reads and writes the settings file at `PATH` instead of `KNULLI_ROM_AGENT_SETTINGS` or `<state_dir>/settings.json`. | Empty or containing control characters: code 2. |
| `--no-settings` | - | Skips loading and saving `settings.json`; opens the settings menu read-only so changes stay in memory and all six actions are refused with `settings.status_read_only_action`. | - |
| `--preview DIR` | path | Renders the ten canvas screens to `NN-<screen>.ppm` and `.png` in `DIR` without opening SDL; writes nothing (no state, no settings) while it still reads `settings.json` like a normal run (theme, language, chips and idle timeout) and honors `--theme` and `--lang`. | Empty or containing control characters: code 2. Render or write failure: code 1. |
| `--version` | - | Prints `KnulliROM-Agent 1.0.0` and exits with 0; loads no configuration, imports no `rich` and creates no files, directories or logs. | - |
| `--check` | - | Runs the English preflight and exits with 0 or 1; imports no `rich`, creates no files or logs and makes no API calls. | Any mandatory failure: code 1. |
| `-h`, `--help` | - | Prints English CLI help and exits with 0. | - |

- **Mode priority:** `--version` > `--help` > `--check` > `--preview` > normal run or `--dry-run`. `--version` and `--check` can be combined with configuration flags (`--config`, `--roms-root`, `--state-dir`); `--lang` does not affect `--check` output, which is English CLI text.
- **Exit codes:** `0` success (normal exit via `/exit`, EOF on piped input, `--version`, `--check` with no mandatory failures, `--preview` completed, `--dry-run` completed); `1` runtime failure (invalid configuration or missing default `config.yaml`, `--check` with a mandatory failure, missing `rich` on a real run, `termios` error, SDL2 display/window failure, unhandled error); `2` CLI usage error (unknown flag, invalid or missing value, explicit missing `--config`, empty path). Startup errors are printed to stderr in English with an `error: ...` prefix and never show secret values.
- **`--dry-run`:** not an offline mode (it may read the network for search, metadata and the model), but it does not download or write anything: it creates no `roms_root`, `state_dir`, `tmp`, lock or logs; it does not create, modify or delete `.part` or `.meta` files or resume partials; it does not clean old partials; it does not extract archives; it does not generate `.m3u` files; it does not add history; it does not persist the learned lexicon; it does not quarantine corrupt files. At download time it prints a localized simulation line with the URL, computed destination path, expected size and resulting free space, treats the download as completed and continues to the final message. It may read configuration, `settings.json` (unless `--no-settings`), `history.json`, `user_lexicon.json`, lexicons, dictionaries and `disk_usage` on the nearest existing ancestor without creating directories.
- **`--check` (preflight):** prints one line per check with `[ok]`, `[warn]` or `[fail]`: Python version (`>= 3.10`, mandatory), `rich`, `pygments`, `markdown_it` and `mdurl` modules locatable (mandatory; suggests `scripts/bootstrap.sh` when missing), valid configuration (mandatory, with `file:line:column` and no values), `roms_root`/`state_dir`/`temp_dir` paths using the nearest-existing-ancestor rule (mandatory; reports `"will be created at startup"`), space and minimum reserve (informational; warns below reserve or above 90 % usage), API key presence and source without the value (warns when missing, when it comes from a file or when the file is readable by group/others), HTTPS probe of `archive.org`, the `llm.base_url` host and `pypi.org` (4 s each; any failure is a warning), tools (`vaixterm`, `7z`/`7zr`, `unzip`) and dictionaries, and locale (`LANG`/`LC_ALL` and initial language). It exits with 1 only if there is a mandatory `fail`; `warn` does not change the code. If configuration could not be loaded, path checks use defaults and are marked unverified.

## Quick commands

Typing `/` at the start of the line opens a command dropdown filtered by prefix (folded without accents or case), navigable with Up/Down and completable with Tab (Select); Enter (Start) executes it when the name or alias matches exactly. Names, aliases and usage strings live in `data/commands.json`; Python uses canonical English identifiers (`help`, `systems`, `history`, `cancel`, `clear`, `language`, `space`, `exit`) and English aliases work in any interface language.

If the sent text starts with `/`, it never goes to the model: it is either a recognized command or alias, or the app answers locally with the localized "unknown command" message from `i18n` pointing to `/help` (or `/ayuda` in Spanish). Commands are always resolved locally, without network or LLM calls; they do not write state by themselves (`/history` only opens the history panel, whose explicit actions handle deletion or redownload). Matching is case-insensitive and trims surrounding spaces. A command with extra arguments (except `/lang`) prints its localized usage and does nothing; for example `/history 5` is invalid usage and changes no state.

The table lists English command names and the localized Spanish command names from `data/commands.json`; these Spanish strings are command names, not prose.

| English command | Alias | Localized Spanish command | Semantics |
|---|---|---|---|
| `/help` | - | `/ayuda` | Prints localized help to the transcript or opens the scrollable help panel in the canvas UI: how to open the app keyboard, keys per state, the command and alias list, the current interface language and a note that the agent replies in the user's language. Changes no state except the transcript or panel. |
| `/systems` | - | `/sistemas` | Prints the known systems from `data/systems.json` (localized name, folder id and BIOS mark) in a compact width-aware table. Read-only. |
| `/history` | - | `/historial` | With no arguments: in the canvas UI opens the selectable download-history panel with Download again, Delete from history and Cancel; in the terminal UI prints the last downloads (up to 10, newest to oldest: title, system, size, date and path) or a localized empty message. With arguments (for example `/history 5`) shows localized usage and does nothing. The command itself changes no state; explicit actions in the canvas panel follow their own confirmation rules. |
| `/cancel` | - | `/cancelar` | If a worker is active, requests cancellation (like the busy cancel keys) and shows a localizing "cancelling" message. Otherwise, if a selection, confirmation or keyboard is open, closes or discards it and clears pending candidates; if nothing is active, shows the localized "nothing to cancel" message. Never calls the model. |
| `/clear` | - | `/limpiar` | Session reset: clears the buffer, suggestions, keyboard, dialog, pending candidates, file tokens and the conversation history sent to the model. Clears the transcript panel in the canvas UI; in the terminal it attempts to clear the visible screen with `ESC[2J ESC[H ESC[3J` only in live mode (in plain mode it prints a separator line; never uses the alternate screen) and shows a localized "session cleared" message. Does not erase state files, download history, learned lexicon, interface language or configuration. |
| `/lang` | - | `/idioma` | With no arguments shows the current interface language and usage (`/lang en\|es\|fr\|de\|it\|pt-BR\|auto`). With any of `en`, `es`, `fr`, `de`, `it` or `pt-BR` switches the interface immediately and fixes the language for the session (disables automatic switching). With `auto` re-enables automatic detection only when `ui.language` is `auto`; if it was fixed by config or `--lang`, replies with localized usage. Any other argument shows localized usage. Does not change the agent reply language and does not write `config.yaml`. |
| `/space` | - | `/espacio` | Shows free space on the filesystems of `paths.temp_dir` and `paths.roms_root`, the minimum reserve (`min_free_reserve_mb`) and whether the reserve is met, using read-only `check_space`, which resolves the nearest existing ancestor without creating directories and never calls `disk_usage` on a nonexistent path. Also reports the configured path and resolved ancestor. With nonexistent paths it replies without creating anything. With arguments, shows localized usage. |
| `/exit` | `/quit` | `/salir` | If a worker is active, requests cancellation and waits for completion (same path as a normal cancellation, keeping the partial download for resume); if the worker is stuck after the grace period, shows a localized warning, closes in bounded fashion and exits with code 1 after restoring `termios` and stopping `Live`. Then closes the keyboard or dialog, restores `termios`, closes the log and exits with 0. If idle, exits immediately with 0. Does not ask for confirmation and writes no extra state. |

- From the app keyboard, the **Commands/Recents** layer only inserts the command text into the input; it does not execute it. The user sends it with Start and it is resolved by the same command registry.
- `/cancel`, `/clear` and `/exit` act on UI or worker state; `/help`, `/systems`, `/history` and `/space` open panels or print locally (with `/history` selectable in the canvas UI and read-only in the terminal UI); `/lang` only changes the interface. None of them calls the LLM client; choosing Download again from the canvas history panel starts the normal confirmed download flow.
- If a confirmation dialog is open, a submitted command is processed as a command and the dialog stays open except for `/cancel`, `/clear` and `/exit`.

## Configuration

### File, YAML subset and strict validation

The default configuration is `<project>/config.yaml`, independent of the CWD. `--config PATH` accepts another path (relative to the CWD). A missing default `config.yaml` is a startup error (code 1); an explicit missing or unreadable `--config` is a usage error (code 2), even with `--check`. Invalid content in a readable file gives code 1.

The app does not use PyYAML at runtime: it parses `config.yaml` with its own strict YAML-subset parser (`core/config.py`). It accepts nested maps with keys `[a-z][a-z0-9_]*`, block sequences of scalars (`- item`), `null`/`~`, `true`/`false` booleans, integers, decimals, double-quoted strings (JSON escapes) or single-quoted strings (`''`), plain scalars, `#` comments and LF or CRLF line endings in UTF-8 without BOM. It rejects with `file:line:column: key.path: message`: tabs, unterminated quotes, duplicate keys (reporting the first line), flow collections (`[ ]`, `{ }`), anchors and aliases (`&`, `*`), tags (`!`), block scalars (`|`, `>`), multiple documents (`---`, `...`), multiline scalars, complex keys, nested lists or lists of maps, invalid indentation and any construct outside the subset. Missing keys take code defaults.

Schema validation is strict:

- **Unknown keys:** rejected with `ConfigError`/`config_error` naming the key path and its `line:column`, never the received value. This includes retired v2 keys (`download.use_aria2c`, `search.web_search.*`, `search.providers`): they are neither accepted nor silently ignored. There are no dead keys in the schema and every example key has an effect.
- **Types, enums and ranges:** booleans must be booleans (not `"true"` or `1`); integers reject booleans and floats; decimal fields accept integers and convert them; lists must be lists of strings; enums and ranges are the ones shown in `config.yaml` comments. In particular `llm.thinking` accepts `null`, `"adaptive"` or `"disabled"` (default `"adaptive"`), `llm.max_tokens` is between 1024 and 16384, `llm.read_timeout_s` is between 5 and 20 and `llm.timeout_s` is between 1 and 300.
- **Paths:** `paths.*` must be absolute; relative paths and `~` are rejected. Empty (or absent) `paths.temp_dir` derives `<state_dir>/tmp` and is recalculated when `--state-dir` moves the state; a non-empty explicit `temp_dir` is resolved and must stay inside `state_dir`, otherwise it is a configuration error telling you to empty `paths.temp_dir`. `state_dir` must not be inside `roms_root`, nor `roms_root` inside `state_dir`.
- **No secrets in errors:** errors show the path, line, column and expected constraint, but never the received value; in particular never `llm.api_key` or keys with `key` or `token` in their name.

### Main defaults

`config.yaml` ships the same defaults with English comments; you can edit your values and leave any key at its default.

| Section | Keys and defaults |
|---|---|
| `llm` | `base_url: "https://api.minimax.io/anthropic"`, `api_key: ""`, `api_key_env: "ANTHROPIC_API_KEY"`, `model: "MiniMax-M4"`, `max_tokens: 8192` (1024..16384), `thinking: "adaptive"` (`null \| "adaptive" \| "disabled"`), `effort: "low"` (`null \| "low" \| "medium" \| "high" \| "xhigh" \| "max"`), `timeout_s: 60` (1..300), `read_timeout_s: 10` (5..20), `retries: 2` (0..5), `anthropic_version: "2023-06-01"`. |
| `ui` | `language: "auto"` (`auto \| en \| es \| fr \| de \| it \| pt-BR`), `max_results: 8` (1..8, default 8), `preferred_regions: ["USA", "World", "Europe"]`, `large_file_mb: 512` (1..65536), `color: "auto"` (`auto \| always \| never`). |
| `paths` | `roms_root: "/userdata/roms"`, `state_dir: "/userdata/system/knulli-rom-agent"`, `temp_dir: ""` (empty derives `<state_dir>/tmp`), `bios_root: "/userdata/bios"`. |
| `search` | `max_items: 8` (1..20), `max_files_per_item: 200` (1..500), `max_candidates: 50` (1..100), `page_size: 50` (1..100), `max_pages: 2` (1..5), `query_max_chars: 256` (32..512), `metadata_delay_ms: 250` (0..5000), `metadata_workers: 4` (1..8), `dats_enabled: true`, `dats_refresh_days: 30` (1..365), `cache_max_entries: 64` (1..512), `cache_ttl_s: 3600` (1..86400), `timeout_s: 20` (5..120), `retries: 2` (0..5). `page_size * max_pages` cannot exceed 10000. |
| `download` | `allowed_hosts: ["archive.org", "*.archive.org"]`, `connect_timeout_s: 20` (1..60), `read_timeout_s: 30` (1..120), `stall_timeout_s: 60` (5..300), `max_attempts: 3` (1..5), `retry_backoff_base_s: 2` (1..60), `retry_backoff_max_s: 60` (1..60), `max_redirects: 5` (0..10), `chunk_size_bytes: 65536` (4096..1048576), `max_download_mb: 2048` (1..16384), `free_space_factor: 1.1` (1.0..3.0), `min_free_reserve_mb: 1024` (0..8192), `cleanup_max_age_h: 24` (1..720). |
| `download.extract` | `max_zip_entries: 200` (1..10000), `max_extract_file_mb: 1024` (1..8192), `max_extract_total_mb: 2048` (1..16384), `max_extract_ratio: 100` (10..1000), `max_7z_mb: 128` (1..1024). |
| `input` | `predictor: true` (disable with `--no-predictor`), `max_suggestions: 4` (1..6). |
| `state` | `history_limit: 200` (10..1000), `user_lexicon_limit: 2000` (100..10000), `max_state_file_bytes: 1048576` (1024..16777216), `log_max_bytes: 1048576` (4096..16777216), `log_backups: 2` (0..10). |

**Resumable downloads:** partial data lives in `paths.temp_dir` under the deterministic base `sha256(url + NUL + destination)[:16]` plus `-<filename>`; the data file is `.part` with a `.meta` sidecar. `download.cleanup_max_age_h` (default 24, range 1..720) is the age in hours after which startup deletes stale `.part` and `.meta` partial files; the settings **Discard partial downloads** action removes them immediately after confirmation. `--dry-run` never creates, modifies or deletes partials.

Value precedence: code defaults < `config.yaml` < `settings.json` < CLI flags (`--roms-root`, `--state-dir`, `--theme`, `--lang`, `--color`, `--no-predictor`). Environment variables are used for the settings path (`KNULLI_ROM_AGENT_SETTINGS`), the API key (the variable named by `llm.api_key_env`), the initial locale when `ui.language` is `auto`, and the optional SDL input log (`KNULLI_ROM_AGENT_INPUT_LOG=1`).

About `llm.thinking`: the default is `"adaptive"` and it is omitted from requests only when `null`. MiniMax documentation warns that MiniMax-M4 rejects `"disabled"` with HTTP 400/422; when that happens the client retries once without `thinking`/`output_config` and caches the capability for that client/model. `llm.max_tokens` counts thinking tokens too; the client defaults to 8192 and never sends `temperature`, `top_p` or `top_k`.

### Settings file (`settings.json`)

The settings menu stores only the keys set in the menu, in a versioned JSON file (`{"version": 1, ...}`, sorted keys, two-space indent and a trailing newline). The path is resolved in this order: `--settings PATH`, then the `KNULLI_ROM_AGENT_SETTINGS` environment variable, then `<state_dir>/settings.json`; `--no-settings` skips the file entirely. `config.yaml` is never written by the app.

- **Shape and missing keys:** each key set in the menu is stored with its value; an absent key or `null` means no override, so the `config.yaml` value or code default applies. The stored keys are `language`, `theme`, `max_results`, `preferred_region`, `predictor`, `dats_enabled`, `large_file_mb`, `show_battery`, `show_clock` and `idle_timeout` (seconds: `0`, `60`, `300`, `600` or `1800`; default 300).
- **Precedence:** code defaults < `config.yaml` < `settings.json` < CLI flags (`--lang`, `--color`, `--no-predictor`, `--theme`). The CLI flags are one-run overrides and are never saved; `--check` stays configuration-only and does not read `settings.json`.
- **Atomic writes and safety:** saves use a temporary file in the same directory, `fsync` and `os.replace`. A file that cannot be parsed is quarantined as `settings.json.corrupt-<UTC stamp>` when the store is writable; a newer schema version, unknown keys or invalid values fall back to the affected defaults with a warning and leave the file untouched. Loading never creates the directory.
- **Restore defaults:** clearing every override removes `settings.json` instead of writing an empty file.
- **Read-only modes:** `--dry-run` and `--no-settings` write nothing, create no directory and quarantine nothing; the menu opens with changes kept in memory and all six settings actions refused with `settings.status_read_only_action`.

### API key and `.env`

The API key is resolved in this order; an empty or whitespace-only value counts as absent:

1. The environment variable named by `llm.api_key_env` (default `ANTHROPIC_API_KEY`).
2. A `.env` file next to the `config.yaml` in use and, if it does not define the variable, `<project>/.env`. The first one that defines it wins.
3. `llm.api_key` inside `config.yaml`.

If there is no key, the app does not fail: it enters no-LLM mode and tells you in one line. The full flow (search, selection, confirmation, download, extraction and saving) keeps working through the local intent, selector and confirmation rules.

To use `.env`, copy `.env.example` to `.env` and fill only what you need:

```dotenv
# Copy to .env and fill only the variables you need.
# The app reads this file with its own parser: no shell expansion, no command substitution.
# Real environment variables take precedence over .env and over config.yaml.
ANTHROPIC_API_KEY=
```

The `.env` parser is built in (`load_dotenv`): UTF-8 without BOM; ignores empty lines and `#` comments (with optional leading spaces); accepts an optional `export ` prefix; `NAME=VALUE` with `NAME` `[A-Za-z_][A-Za-z0-9_]*`; it does **not** expand `$VAR`, backticks, command substitution or line continuations. An unquoted value is trimmed and ends at `#` preceded by a space or at end of line; single quotes are literal until the closing quote; double quotes allow only `\\` and `\"` as escapes and after the closing quote only spaces or a comment are allowed. A duplicate variable in the same file is an error with `line:column`. Values with control characters are rejected when used as a key; they are never exported to `os.environ`.

**Precedence and warnings** (once per run, in English in the log and as one localized line in the UI, never with the value):

- If the key comes from `.env` or `config.yaml`, it warns you to prefer the environment variable.
- If the contributing file has group or other read bits (`st_mode & 0o044`), it warns that exFAT and SMB shares do not enforce Unix permissions and that you should use the environment variable. `--check` reports the source (`env:NAME`, `dotenv:<path>`, `config:<path>` or `missing`) and these warnings without the value.
- **SMB/exFAT warning:** `/userdata` is shared over SMB (user `root`, default password `root`) and `chmod` does not protect secrets on exFAT. Do not store the key in `/userdata` if the share is exposed: use the environment variable in the session or remove the secret from the share. `config.yaml` and `.env` in `/userdata/knulli-rom-agent` are readable over SMB.

The key is wrapped in an `ApiKey` object whose `repr` and `str` show `<redacted>` and whose only access to the value is `reveal()`. The key is never printed, logged, returned to the model or forwarded on redirects. The `x-api-key`, `Authorization` and `anthropic-version` headers are built only from `reveal()` and validated values without CR/LF or control characters.

### Input log

Setting `KNULLI_ROM_AGENT_INPUT_LOG=1` (also `true`, `yes` or `on`) in the process environment appends one line per raw SDL event and per resolved action to `<state_dir>/input.log`. Typed characters are logged only as `char`, never as the typed text. When the state directory is unavailable or in `--dry-run`, the lines go to stderr instead; the state directory is never created for the log. The variable is read from the process environment, not from `.env`.

## Tools, downloads, systems and BIOS

- **Internet Archive search and preselection:** `tools/search.py` builds quoted field clauses (`title`, `identifier`, `subject`), optional canonical DAT title aliases and `mediatype:software`; it does not search `text:` or `description:`, include system aliases in the query, or backslash-escape Lucene operators inside quoted phrases (Internet Archive rejects escaped hyphens with a backend error). Search fetches up to `page_size * max_pages` docs with `subject`, `format`, `collection`, `emulator` and `emulator_ext`, ranks them locally (query/title coverage, curated platform markers, extra-token, bundle, cross-platform and non-software penalties, small downloads tie-breaker) and probes metadata only for `max_items` selected docs in bounded parallel (`metadata_workers`, 1..8), preserving selected order, cancelling pending probes and reporting per-item progress. Platform markers no longer use generic aliases that collided across systems (`nes` is not a SNES marker and `final`/`advance`/`color` are not platform markers); known Internet Archive `emulator` ids map through an allowlist, and foreign virtual platforms (Windows/PC, Android, iOS, PS2/3/4/5, Wii U, Xbox, Switch, 3DS) are rejected for console targets. For ambiguous container formats (`zip`, `7z` and shared disc images), evidence from `subject`, `collection`, `title`, `identifier`, filename and metadata format must be consistent with the requested system; a Game Boy search rejects GBC/GBA-tagged zips, and known BIOS archives such as `neogeo.zip` are filtered out. Explicit-system searches keep the extension fallback for items with no platform evidence at all, while all-console searches exclude unverified containers and infer a system only from positive metadata evidence or an unambiguous extension. All-console preselection stratifies the `max_items` metadata budget across platform buckets, classifies each file by evidence, limits groups to `ui.max_results` (default 8) with round-robin per-system quotas (surplus slots go to groups with more matches), flattens candidates contiguously by group and computes per-system DAT verification/index lookup lazily. Region filtering runs before quotas so empty groups disappear. `detect_system` weights longer, more specific title cues over generic franchise words (for example `Crisis Core Final Fantasy VII` resolves to PSP, `Alex Kidd in Miracle World` to Master System), and the default `ui.max_results` is 8 so searches return up to eight candidates when available.
- **No-Intro/Redump DAT metadata:** `data/dats.json` maps 78 KNULLI systems to libretro-database DAT files pinned to commit `2e90a30e1d9c97d254d4a8cf1a73c0c92a33c6d8`. On the first search for a mapped system, `tools/dats.py` downloads the DAT to `<state_dir>/dats/<system>.dat` (bounded 8 MiB per file and 64 MiB total, refreshed after `dats_refresh_days`, stale cache fallback with retry backoff on errors, no writes or fetch in read-only/dry-run modes, refusing symlinked cache directories), parses ClrMamePro entries and caches the index in memory. Canonical titles expand queries; a candidate whose `md5` or `sha1` matches a DAT ROM is marked `DAT verified`, receives the canonical `dat_name` and, for verified single-ROM non-archive files with the same extension, the canonical DAT filename. DAT failures, disabled settings and unmapped systems fall back to the plain search without blocking it.
- **Installed-game warning:** `prepare_download` compares normalized title keys in the destination system folder (region and revision tags ignored, disc number preserved) only when no exact filename collision exists, and appends the raw `installed:<filename>` warning token that both interfaces localize; exact filename collisions keep the existing collision warning only.
- **Downloads without `aria2c`:** everything uses the standard-library `urllib` and streams into `<state_dir>/tmp`; size and MD5/SHA1 checksums are validated when the candidate reports them, HTML/JSON/XML responses with code 200 and mismatched magic bytes are rejected, and only transient errors are retried honoring `Retry-After`. Completed single files move to the system folder with `os.replace`, archives extract into staging, and staging older than `cleanup_max_age_h` (24 h) is cleaned at startup.
- **Resumable downloads:** `partial_base_path` builds the stable temporary base `<temp_dir>/<sha256(url + NUL + destination)[:16]>-<filename>`; the data file is `<base>.part` and its sidecar is `<base>.part.meta` (the `.meta` file, written atomically and holding URL, expected size, `ETag`/`Last-Modified` validator, hashes and `bytes_written`). A partial whose metadata URL or expected size is missing or does not match is discarded and started fresh. A new attempt or a new session resumes from the bytes on disk by sending `Range: bytes=<offset>-`, with `If-Range: <validator>` only for a strong `ETag` (not `W/`) or `Last-Modified` when no `ETag` is stored; a 206 with the matching validator appends (a changed or missing validator, weak ETag or missing stored validator discards the partial and restarts from zero once), a 200 restarts from zero and resets the stored validator, and a coherent 416 whose total matches the bytes on disk validates size, hashes and magic and completes, while an incoherent 416 deletes both files. Cancellations and transient failures (network/timeout, HTTP 408/429/500/502/503/504 after retries, incomplete body, stall) keep `.part` + `.meta` with `bytes_written` synced; terminal and integrity failures (blocked host, 401/403/404/410, incoherent 416, bad magic, checksum mismatch after the one restart, size mismatch, empty file, too large) delete both. For a valid matching partial, `prepare_download` adds the `resume:NN` warning token (localized as `resume.available`) and subtracts the bytes already on disk from the space check when the part is not larger than the known size. Startup `cleanup_stale_partials` removes regular `.part` and `.meta` files older than `download.cleanup_max_age_h` (24 h), and the **Discard partial downloads** settings action (`settings.confirm_discard`, result `settings.done_discard`) removes every partial in the temporary directory after confirmation; `--dry-run` never creates, modifies or deletes partials.
- **History actions:** the selectable **History** panel in the canvas UI (also opened by `/history`) lists up to 20 newest-first records with a cursor, scrolling window and detail block; **D-pad** moves, **L1/R1** page, **East (A)** opens **Download again** / **Delete from history** / **Cancel**, and **South (B)** closes the menu or panel. **Delete from history** asks `history.confirm_delete` with **Cancel** focused and calls `state_store.delete_history_entry(index)` to remove only that record from `history.json`; it never deletes ROM files. **Download again** closes the panel and returns the record to the app loop, which starts a fresh turn, registers the recorded `source_url` as user provenance and runs the normal download pipeline for the record's system with its stored title, filename, size and `md5` (expected hash when present): validation, `prepare_download`, the normal confirmation with collision handling and the approval gate, then download; a cancelled confirmation records nothing and an unusable URL or system shows `history.error_redownload` (`This entry cannot be downloaded again.`). In `--dry-run` the store is read-only and deletions do not write. The terminal UI history stays a read-only printout.
- **Allowed hosts:** `download.allowed_hosts` defaults to `archive.org` and `*.archive.org` only (the wildcard covers subdomains, not the bare domain). Every URL and every redirect must be HTTPS on the standard port, without userinfo, sensitive query strings or IP addresses; downgrades are rejected and sensitive headers are never forwarded. Widening `allowed_hosts` is your decision and is documented as a risk.
- **Space before downloading and before extracting:** free space is checked on the filesystem of `state_dir`/`roms_root` with the minimum reserve (`min_free_reserve_mb: 1024`) and factor (`free_space_factor: 1.1`). Before extracting, the extracted size is estimated (ZIP central directory or `.7z` listing) and space is checked again; if it does not fit, nothing is extracted. If `/userdata` usage is above 90 %, the help line and the download confirmation show a visible warning.
- **Device tools:** `unzip` 6.00 and `zipfile` for `.zip`; `7zr` (or `7z` 17.05) only for small `.7z` archives. On this console `7z` fails when run from another directory because it looks for `./7z.so`: it is invoked with `cwd` equal to the resolved binary directory (`Path(which("7z")).resolve().parent`, `/usr/bin` on this device) and `7zr`, which works from any CWD, is preferred. Large `.7z` archives are risky because of memory (1 GB): `extract.max_7z_mb` defaults to 128 MiB and a larger `.7z` or a missing extractor is rejected with a clear alternative. `.rar` files are not supported. `curl`, `wget`, `rsync` and `sha256sum` exist on the device for system tasks; the app does not need `aria2c`. There is no web search in v1.
- **Systems and extensions:** folder names are KNULLI's (not generic Batocera ones): for example Sega CD is `segacd`. The source of truth is KNULLI's `es_systems.yml`, the live copy `/usr/share/emulationstation/es_systems.cfg` and `/userdata/roms/<system>/_info.txt`; `data/systems.json` uses those names and extensions and distinguishes direct ROM extensions, container extensions (`zip`, `7z`), playlists (`.m3u`), disc descriptors and companion extensions. Verified extensions: `psx`: `cue img mdf pbp toc cbn m3u ccd chd iso`; `psp`: `iso cso pbp chd`; `dreamcast`: `cdi cue gdi chd m3u`; `fbneo`, `mame` and `neogeo`: only `zip`/`7z` (kept packed, never extracted); `ports`: `sh squashfs` (not downloadable). In search, files outside the system's list are filtered out and never offered; a direct URL or local file with an unknown extension still asks for explicit confirmation.
- **Search filters and agent skill:** `data/skills/rom-search/SKILL.md` is loaded by `core/skills.py` and appended to the base system prompt, so the agent uses `search_roms` with `system: null` and `all_systems: true` when no console was named (receiving up to eight candidates grouped by system), resolves an explicit canonical system with `detect_system` only when needed, prefers direct individual ROMs over bundles or archives (except packed arcade systems), selects pending candidates by their 1-based index and reports the current network or tool state instead of retrying blindly. The SDL2 canvas search-first route does not wait for the LLM: it defaults to the all-console search, resolves manual dropdown choices or explicit text systems with precedence over the global scope, and calls the same deterministic search tool; it resolves a concrete system for pasted URLs. Deterministic guards in `tools/search.py` enforce the same policy regardless of the model: every candidate is checked against the target system and its allowed extensions when `system` is provided, and when `system` is omitted the detected title system must accept the extension (an incompatible `.exe` is discarded instead of being remapped to another platform) while titles without a clear system require an unambiguous extension match. Executables such as `.exe` are only accepted by systems that declare them (Amiga and Cave Story); custom or alternate providers are post-filtered too.
- **Archive contents and direct URLs:** extracted `.zip`/`.7z` entries must be compatible files for the target system, and nested containers are ignored rather than treated as ROMs. For a direct URL, an LLM-supplied `filename` must keep the URL's file extension, so an `.exe` link cannot be renamed to `.sfc` before confirmation. Search failures, timeouts and provider errors surface as warnings in the current result; the skill tells the agent to relay them and offer a retry or a direct link.
- **Multi-disc and `.m3u`:** when there are several discs, an `.m3u` is generated with relative paths in numeric order inside the system folder (or next to the discs), never overwriting an existing one: if one exists, a deterministic suffix such as `Base (2).m3u` is used. Files are saved to `/userdata/roms/<system>/`; if the name already exists (case-insensitive comparison because exFAT is case-insensitive) a ` (2)`, ` (3)` suffix is added and nothing is ever silently overwritten.
- **Arcade systems:** `fbneo`, `mame` and `neogeo` keep the `.zip` or `.7z` intact in the system folder; they are not extracted.
- **BIOS:** the check uses `data/bios_requirements.json`, derived from the authoritative manifest `/userdata/bios/readme.txt` (which includes subfolders such as `dc/`). It verifies each system's BIOS with its subfolders and ZIP members, not with a simple "there is some file in `/userdata/bios`". If a system's BIOS is missing, the confirmation shows a warning but does not block the download. A missing `readme.txt` or a system that requires no BIOS is not an error. On the verified console the PSX, Sega CD and Dreamcast BIOS files are present; no warnings are shown for those systems.
- **EmulationStation and `.sh` launchers:** `shGenerator` runs launchers with `/bin/bash <script>` and their stdout/stderr go to `/userdata/system/logs/es_launch_stdout.log` and `es_launch_stderr.log`. EmulationStation rewrites gamelists on start and exit; to refresh use `knulli-es-swissknife --restart` or `/etc/init.d/S31emulationstation restart`. The app does not update ROM gamelists by itself: it tells you when to refresh them or restart ES.

## Space, exFAT and SMB

- **`/userdata`:** exFAT over FUSE (`fuseblk`), 112 GB with only about 4.4 GiB free (97 % used), no symlinks and shared over SMB (`root`/`root`). Space is tight: the prior check with a 1024 MiB reserve and 1.1 factor is mandatory, and a file that does not fit is rejected showing how much is needed and how much is free. If you free space, large downloads become possible again; the installer and the app warn when usage is above 90 %.
- **`/tmp` is a 487 MB tmpfs:** it is not used for downloads or ROMs. Temporary files go to `<state_dir>/tmp`, on the same filesystem as the destination, and are moved with `os.replace`; cancellations and transient failures keep a deterministic `.part` + `.meta` pair for resume, integrity and terminal failures delete it, and startup removes partials and staging older than `cleanup_max_age_h` (24 h).
- **No symlinks or hard links:** symlinks and hard links are not relied upon in `/userdata`; names are validated and writes are atomic (`fsync` when the filesystem supports it, `os.replace` and `.corrupt-*` quarantine for damaged JSON). On exFAT, file `fsync` and `os.replace` may fail or degrade differently on power loss; state is written atomically and recovered through quarantine, but exact durability under power loss is not guaranteed.
- **Permissions:** `chmod` does not protect secrets on exFAT and POSIX permissions are not preserved. `rsync` is always used with `--no-perms --no-owner --no-group`; the launcher does not depend on the execute bit because ES runs it with `/bin/bash`. The console's SMB share can read `config.yaml`, `.env`, logs and history: do not store secrets there if the share is exposed.
- **Instance lock:** `state_dir/agent.lock` prevents two instances using an exclusive `flock`, with an `O_CREAT|O_EXCL` fallback carrying PID/time when `flock` is unsupported (`ENOLCK`/`EOPNOTSUPP`, common on some FUSE mounts). An orphan lock is reclaimed only when the PID is dead and it is older than 24 h; a live PID's lock is never stolen. `--dry-run` and `--check` do not acquire the lock.

## Logging and redaction

- The app writes `<state_dir>/agent.log` through a single `RotatingFileHandler` in UTF-8, format `%(asctime)s %(levelname)s %(name)s: %(message)s`, logger `knulli_rom_agent`. It adds no console handler: the canvas UI owns the screen and the terminal UI owns the terminal. Log messages are always in English.
- Rotation: `state.log_max_bytes` (default 1048576, 1 MiB) and `state.log_backups` (default 2). At most `agent.log`, `agent.log.1` and `agent.log.2` remain (3 files). The log is created only when a real run starts: `--version`, `--check` and `--dry-run` create no files, directories or logs. `--state-dir` moves the log together with state.
- Redaction: `redact_secret` is applied in the logging filter and before showing errors. It replaces with `[redacted]` the resolved secret (if not empty or `None`) and any value of `Authorization`, `Proxy-Authorization`, `x-api-key`, `api_key`/`api-key` (case-insensitively) and `Bearer <token>`. Request/response bodies and complete headers are never logged: only method, URL without sensitive query, status, sizes and duration.
- The launcher, the canvas UI's redirected stdout/stderr and the bootstrap write their diagnostics to `<state_dir>/launch.log`; EmulationStation captures launcher stdout/stderr in `es_launch_stdout.log` and `es_launch_stderr.log` for other tools.

## Security

- **KNULLI default credentials:** SSH comes with user `root` and password `linux`; SMB comes with `root`/`root`. Change the default password and disable SSH, SMB or WiFi if you do not use them. The default SSH host is `KNULLI`.
- **Secrets:** prefer the environment variable for the API key; `.env` and `config.yaml` under `/userdata` are readable over SMB and `chmod` does not protect them on exFAT. The key is never shown in logs, errors, `--check`, the screen or messages to the model, and is never forwarded on redirects.
- **Untrusted text:** titles, filenames, metadata, provider errors and pasted text are sanitized (C0/C1 controls, ANSI/OSC, DEL and bidi removed) and always drawn as plain text without interpreting Rich or canvas markup.
- **Mandatory confirmation and provenance:** the model cannot skip confirmation or invent URLs, paths, sizes, filenames or systems. URLs must have been typed by the user or come from canonical candidates; there is a single confirmation gate with an internal single-use approval token that is never shown to the model. `select_candidate` does not download; `download_rom` reuses the current approval only for the same canonical fingerprint (system, URL, filename, title, size, MD5, SHA1 and source). A local file supplied by the user is moved only with an opaque session-issued `file_token`.
- **Network:** Downloads and redirects are HTTPS only to `download.allowed_hosts`, with no credential forwarding; no `aria2c` and no web search in v1. DAT metadata, when `search.dats_enabled` is true, uses a separate fixed HTTPS GET to the pinned libretro-database raw path stored in `data/dats.json`, bounded to 8 MiB and accepting only UTF-8 ClrMamePro content, with no user-supplied URL and no query/control parameters; it never fetches ROMs or executes data. The `--check` probe sends no authentication and does not call `/v1/messages`.

## Development and tests

- **Dependencies:** at runtime only `rich==15.0.0`, `pygments==2.21.0`, `markdown-it-py==4.4.0` and `mdurl==0.1.2`, pinned in `requirements.txt` and in `requirements.lock` (JSON with `lock_version: 1`, `python_min: "3.10"`, and per package `name`, `version`, `filename`, `url`, `sha256` and `requires_python`). Every wheel is `py3-none-any` with a 64-hex SHA256.
- **Development-only dependencies (host):** `requirements-dev.txt` includes `-r requirements.txt`, `pytest==9.2.0` and `PyYAML==6.0.2; python_version < "3.14"`. PyYAML is used only as an optional YAML parser oracle in tests; if it is not installed those tests are skipped and the app never imports it at runtime. On Python 3.14 the marker prevents installing PyYAML.

```sh
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

- **CI:** `.github/workflows/ci.yml` runs the suite on a Python 3.10, 3.12 and 3.14 matrix with `pip install -r requirements-dev.txt` and `python3 -m pytest -q`.
- **Network-free host:** tests install an `autouse` network guard that blocks sockets, DNS, `urllib`, `http.client` and network helpers spawned as subprocesses (`curl`, `wget`, `rsync`, `ssh`, etc.); only loopback is allowed, and local-server tests use explicit loopback seams. Clocks and waits are fake, and external binaries (`7z`, `7zr`, `vaixterm`, `rsync`) are simulated by scripts in a temporary PATH. No test downloads wheels or frequency lists, and none touches Internet Archive, PyPI or the model endpoint.
- **On the device:** there is no `pytest` or system `rich`. There you run `scripts/device_smoke.sh` (no mandatory network; `--online` is optional) and the manual "Verify on device" list:

  ```sh
  sh /userdata/knulli-rom-agent/scripts/device_smoke.sh
  sh /userdata/knulli-rom-agent/scripts/device_smoke.sh --online
  ```

  It prints `PASS`/`FAIL` per step, runs with empty `LANG=` and `LC_ALL=`, works inside a `mktemp -d` that it cleans on exit and writes nothing into the project; `--online` is skipped with a clear `SKIP` when there is no network.
- **Canvas UI tests:** `tests/test_sdl_ui.py` exercises the gamepad/keyboard action mapping, the selector/confirm/busy/info state machines, every canvas view at 640x480 with text recording, the CLI `--ui` handling and a full `run_app` dry-run flow with a scripted backend; it also checks that animation frames follow the injected UI clock, that the header rule stays static while the startup splash and busy bar/trace change over time without touching main content, that an idle prompt does not redraw or animate, that cancelling confirmation returns to the same candidate list with the previous selection focused and without researching, that the startup splash advances through localized stages, that offline startup shows the warning panel and online startup stays clean, and that `ui.sdl_ui` imports without `rich`; it presents a frame through SDL2 with `SDL_VIDEODRIVER=dummy` when libSDL2 is installed on the host. Every view can be rendered headlessly because `ui/canvas.py`, `ui/sdl_views.py` and the font loader have no SDL dependency; `--windowed` (or `KNULLI_ROM_AGENT_WINDOWED=1`) opens a 640x480 window on a PC for manual review and `KNULLI_ROM_AGENT_FRAME_DIR=DIR` dumps every rendered canvas frame as a PPM for on-device diagnostics.
- **Test areas:** beyond configuration, logging, the YAML parser and the network guard, the suite covers input and PTY, the app keyboard, the Rich UI at 64x28/60x20/40x12, the SDL2 canvas UI at 640x480, commands, the agent, tools, search, download, extraction, state, files, BIOS, systems, bootstrap, installer, device smoke and documentation. `tests/test_dats.py` covers the DAT parser, title matching, hash lookup, cache refresh/stale fallback/read-only/bounds and catalog integrity; `tests/test_search_dats.py`, `tests/test_search.py`, `tests/test_search_matrix.py` and `tests/test_all_consoles_search.py` cover the quoted query, platform-aware preselection including curated collection markers and `emulator` evidence, cross-platform zip/ISO/BIOS rejection, the ten-console filter matrix, all-console buckets/quotas/DAT, auto-detection cues, grouped SDL/TUI eight-option selection/scroll, confirmation-back focus, cancellation, parallel metadata with barriers, progress and DAT verification/naming; `tests/test_sdl_ui.py` covers the All consoles/Auto/manual scope changes and grouped sticky rail while `tests/test_ui.py` covers grouped TUI headers at compact geometries; `tests/test_download.py` covers installed-game warnings. `tests/test_policy.py` enforces the language policy, absence of emojis, allowed imports and that no Spanish confirmation words or command aliases are hardcoded in Python. `tests/test_docs.py` also checks that every screenshot referenced by this README exists in `docs/screenshots/`.

### Updating versions

Versions are updated by hand: edit `requirements.txt`, update `requirements.lock` (verified version, filename, URL and SHA256) and the relevant test constants; then run the suite and regenerate or fetch the wheels. `scripts/fetch_wheels.py` validates the lock (`lock_version`, `python_min`, `-py3-none-any.whl` names, HTTPS URLs and SHA256), rejects sdists and non-pure wheels, and is idempotent through `vendor/.wheel-lock.json`. `aria2c` and web search remain out of v1.

## Local Git and publishing to GitHub

This project is published at [https://github.com/vdirienzo/knulli-rom-agent](https://github.com/vdirienzo/knulli-rom-agent). To clone it on another PC:

```sh
git clone https://github.com/vdirienzo/knulli-rom-agent.git
cd knulli-rom-agent
```

This section also explains how to create a local Git repository for the project and upload it to GitHub. The repository does not version ROMs, BIOS files, `vendor/`, `.env`, `data/dict/` or caches; the `.gitignore` file at the project root already excludes those artifacts.

### 1. Git requirements and initial configuration

```sh
git --version
git config --global user.name "Your Name"
git config --global user.email "you@example.com"
```

If you already have a global Git configuration, skip the two `git config` commands. To configure only this repository, run the same commands without `--global` inside the project directory.

### 2. Review the project before versioning it

```sh
cd /home/user/Projects/rom-agent
python3 -m pytest -q
python3 main.py --check
test ! -f .env && echo "no local .env file"
```

Make sure `config.yaml` has `api_key: ""` (the real key belongs in an environment variable or in `.env`, which is not versioned). The root `.gitignore` is:

```gitignore
# Local dependencies installed by scripts/bootstrap.sh
vendor/
.vendor-tmp-*/
vendor.old.*

# Secrets and local environment files
.env
.env.local

# Generated frequency dictionaries (scripts/fetch_dicts.py)
data/dict/

# Python bytecode and test caches
__pycache__/
*.py[cod]
.pytest_cache/
.coverage
htmlcov/

# Virtual environments
.venv/
venv/
env/

# Logs and local runtime artifacts
*.log
*.part
*.meta
.state.*
.superpowers/

# Editor and operating system files
.idea/
.vscode/
.DS_Store
Thumbs.db
```

If you add new local files that must not be published, add them to `.gitignore` before running `git add`.

### 3. Create the local repository and the first commit

```sh
cd /home/user/Projects/rom-agent

git init -b main
# If your Git version does not support -b:
# git init && git checkout -b main

git status --short --ignored
git check-ignore -v .env vendor data/dict/en.txt 2>/dev/null || true
```

Check that `git status --short` lists only project files and that `.env`, `vendor/` and `data/dict/` are ignored. Then stage and create the first commit:

```sh
git add .
git status
git diff --cached --stat
git commit -m "Initial commit: KnulliROM-Agent 1.0.0"
git tag -a v1.0.0 -m "KnulliROM-Agent 1.0.0"
git log --oneline --decorate -1
```

Before committing, check that `git diff --cached --stat` does not include `.env`, `vendor/`, `data/dict/`, logs or state files. If you staged a secret by mistake, remove it from the index before committing with `git restore --staged <file>`.

### 4. Create the GitHub repository and push

Option A, with GitHub CLI (`gh`):

```sh
gh --version
gh auth login
gh repo create knulli-rom-agent --private --source=. --remote=origin --push
git push origin v1.0.0
```

Replace `--private` with `--public` if you want a public repository. The `knulli-rom-agent` name is a suggestion; you can use another name.

Option B, creating an empty repository on the GitHub website (without a README, license or `.gitignore` to avoid conflicts) and connecting it from the terminal:

```sh
cd /home/user/Projects/rom-agent
git remote add origin https://github.com/<user>/knulli-rom-agent.git
# SSH alternative:
# git remote add origin git@github.com:<user>/knulli-rom-agent.git

git remote -v
git push -u origin main
git push origin v1.0.0
```

Replace `<user>` with your GitHub username. For HTTPS, use a personal access token or `gh auth login`; for SSH, add your key to GitHub. Do not put tokens or passwords inside the remote URL, in files or in commits. If the remote repository already has an initial commit, integrate it first with `git pull --rebase origin main` and then run `git push -u origin main`.

### 5. Verify the publication

```sh
git status
git branch -vv
git log --oneline --decorate -3
git ls-remote --heads origin
```

On GitHub, check that all project files are present, that `.env`, `vendor/` and `data/dict/` are absent, and that the **Actions** tab runs `.github/workflows/ci.yml` on Python 3.10, 3.12 and 3.14. With GitHub CLI you can inspect the status with:

```sh
gh run list --limit 5
gh release create v1.0.0 --title "KnulliROM-Agent 1.0.0" --notes "First KnulliROM-Agent release."
```

### 6. Workflow for later changes

```sh
cd /home/user/Projects/rom-agent
git switch main
git pull --ff-only

git switch -c feature/my-change
# Edit files and test:
python3 -m pytest -q

git add file1 file2
git status
git diff --cached
git commit -m "Describe the change"
git push -u origin feature/my-change
gh pr create --fill
```

After reviewing and merging the pull request on GitHub, return to `main` with `git switch main && git pull --ff-only`. For a small change in your own repository you can also commit and push directly to `main`, but larger changes are better handled with a branch and a pull request.

### 7. If a secret was exposed

If an API key reached a commit or a push, revoke it and generate a new one first. Deleting the file in a new commit does not remove the secret from history. In a brand-new repository the simplest option is to delete the remote repository, clean the local file, add it to `.gitignore` and recreate the history; if history is already shared, use `git filter-repo` or BFG to purge it, force-push and notify collaborators. Never push `.env`, a `config.yaml` containing an `api_key`, `vendor/` or `data/dict/`.

### 8. Common Git and GitHub issues

| Symptom | Likely cause | What to do |
|---|---|---|
| `Author identity unknown` | Missing `user.name` or `user.email` | Run `git config --global user.name` and `git config --global user.email`. |
| `src refspec main does not match any` | No commits yet or the branch is named `master` | Create the first commit and rename the branch with `git branch -M main`. |
| `remote origin already exists` | The remote is already configured | Change it with `git remote set-url origin <url>`. |
| `Support for password authentication was removed` | GitHub no longer accepts account passwords over HTTPS | Use `gh auth login`, a personal access token or SSH. |
| `Updates were rejected` | The remote has commits that are not local | Integrate with `git pull --rebase origin main` and push again. |
| `git status` shows `.env` or `vendor/` | The file was already tracked before adding `.gitignore` | Remove it from the index with `git rm -r --cached .env vendor` and commit the change. |
| The Actions workflow fails | Dependencies or Python version | Check the job log on GitHub; run `python3 -m pytest -q` locally. |

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| The launcher does not appear in Tools/Ports | EmulationStation did not reread `gamelist.xml`, or the launcher landed in the other scripts system | Restart ES with `knulli-es-swissknife --restart` (or `/etc/init.d/S31emulationstation restart`). Check whether `KnulliROM-Agent.sh` is in `$roms_dir/tools` or `$roms_dir/ports`; the installer prefers Tools and removes an old Ports launcher. |
| `rich` missing or incomplete `vendor/` at startup | Interrupted bootstrap or missing wheels | Run `/bin/bash /userdata/knulli-rom-agent/scripts/bootstrap.sh` (or with `--wheel-dir` offline) and inspect `launch.log`. The launcher also retries the bootstrap when `vendor/rich` is missing. |
| `vaixterm not found` in `launch.log` | An old launcher build looked for VaixTerm | Reinstall with `scripts/install_knulli.sh`: the current launcher runs the SDL2 canvas UI directly and does not need VaixTerm. For the terminal UI launch `python3 /userdata/knulli-rom-agent/main.py --ui tui`. |
| `Could not open the SDL2 interface` in `launch.log` | No display/DRM available, SDL2 failed to open its window, or `--ui sdl` was forced from a headless SSH shell | Start the app from EmulationStation → Tools; over SSH use the terminal UI (`--ui tui`) or check that the stock `libSDL2` is present. |
| Canvas UI starts, but the gamepad does nothing | SDL2 found no joystick, or the pad is not the first device | Keep the pad connected before launching from Tools; a physical/Bluetooth keyboard still works (arrows, Enter, Esc, Tab, typing). Check the process environment or `/userdata/system/knulli-rom-agent/launch.log`. |
| Configuration error with `file:line:column` | Unknown key, wrong type, invalid enum/range, tab or syntax outside the subset | Fix the indicated key. Retired v2 keys (`download.use_aria2c`, `search.web_search.*`, `search.providers`) are rejected: remove them or migrate to v1 `config.yaml`. Also check that an explicit `paths.temp_dir` stays inside `state_dir`. |
| The app starts without the LLM or returns 401 | Missing or invalid API key | Export `ANTHROPIC_API_KEY` in the session or create `.env`; check the source with `--check` (no value shown). The app keeps working in local mode. |
| Warning about `.env`/`config.yaml` permissions | The file is readable by group/others, but exFAT/SMB do not protect permissions | Use the environment variable or remove the secret from the SMB share; do not rely on `chmod`. |
| "Not enough space" or blocked download | `/userdata` at 97 % used with a 1024 MiB reserve | Free space under `/userdata`; check `/space`. The message shows needed and free space. |
| `.7z` extraction fails | `7z` run from another CWD, file larger than `max_7z_mb` (128 MiB) or low memory | Prefer `7zr`; the app invokes `7z` with `cwd` in the binary directory. If it exceeds the limit or no extractor exists, it is rejected with an alternative; `.rar` is not supported. |
| `--check` warns about HTTPS | No network, DNS or TLS on the console | It is a `warn`, not a `fail`: the app can start without network. Check WiFi and date/time if the certificate fails. |
| Two instances or a stale lock | Another instance is running or an orphan lock remains | Close the other instance. A lock is reclaimed only with a dead PID and after 24 h; if the filesystem does not preserve the PID, remove `state_dir/agent.lock` with the app closed. |
| The worker hangs and `/exit` returns code 1 | Stuck operation (`WorkerStuckError`) | Check `pgrep 7zr` and `agent.log`; exit attempts a bounded close and restores the terminal. If a VaixTerm kill left an orphan `7zr`, terminate the process and clean old staging. |
| The terminal looks odd after a crash | VaixTerm killed the child with SIGKILL | Reopen the app; a normal start restores `termios` and cleans partials older than `cleanup_max_age_h`. |
| After reinstalling, the new `config.yaml` is not visible | The installer keeps the existing file | The new file was saved as `/userdata/knulli-rom-agent/config.yaml.new`; review it and replace the old one manually if you want. |
| The launcher does not pick up changes | ES rereads gamelists on start or exit | Restart ES with `knulli-es-swissknife --restart` and open Tools/Ports with East (A) again. |

## Uninstallation

No `pip` is needed. From the PC or over SSH on the console:

```sh
# Installation (code, vendor, local config.yaml and .env):
rm -rf /userdata/knulli-rom-agent

# Optional: state, download history, learned lexicon, logs and temporary files:
rm -rf /userdata/system/knulli-rom-agent

# Launcher (wherever the installer created it), its icon and its gamelist.xml entry:
rm -f /userdata/roms/tools/KnulliROM-Agent.sh
rm -f /userdata/roms/tools/images/knulli-rom-agent.png
rm -f /userdata/roms/ports/KnulliROM-Agent.sh
rm -f /userdata/roms/ports/images/knulli-rom-agent.png
```

Also remove the `KnulliROM-Agent` entry from `$scripts_dir/gamelist.xml` and restart EmulationStation with `knulli-es-swissknife --restart` (or `/etc/init.d/S31emulationstation restart`). Uninstalling never deletes `/userdata/roms` or `/userdata/bios`. If you used an environment variable for the key, nothing is stored on disk; if you used `.env` or `config.yaml`, removing the installation directory removes the secret.

## Legal notice and attribution

- **No piracy or copyright infringement:** KnulliROM-Agent is provided strictly for educational, interoperability, preservation and research purposes. The authors and contributors do not support, encourage, condone or facilitate piracy, unauthorized copying or copyright infringement. The project is not intended to promote or enable the acquisition of copyrighted games without authorization.
- **ROMs and BIOS files:** KnulliROM-Agent does not include, host, bundle or distribute ROMs, BIOS or firmware files, encryption keys or copyrighted game content. It is only a client and automation tool that queries publicly accessible sources such as Internet Archive and downloads files that the user explicitly selects and confirms. It does not guarantee that any file is legal in your jurisdiction or that it is authorized by the rights holder.
- **User responsibility:** You are solely responsible for how you use this software and for verifying that you have the legal right to download, store, emulate and use any game, ROM, BIOS or other file where you live. Only use the app with content you legally own or that is lawfully distributed, such as homebrew, public-domain software or authorized freeware. Downloading or distributing commercial ROMs or BIOS files without permission may violate copyright, anti-circumvention and other laws (including the DMCA and equivalent local legislation). Do not use this project to infringe intellectual property rights.
- **No affiliation or endorsement:** KnulliROM-Agent is an independent project. It is not affiliated with, sponsored by or endorsed by Nintendo, Sega, Sony, Atari, SNK, Bandai Namco, any other game publisher or console manufacturer, Internet Archive, KNULLI, Batocera or Anbernic. All product names, trademarks and registered trademarks are the property of their respective owners.
- **Project license:** the KnulliROM-Agent source code, documentation and original assets are released under the MIT License; see `LICENSE`. Third-party libraries, data and embedded font glyphs remain under their respective licenses listed below.
- **No warranty and limitation of liability:** The software is provided "AS IS", without warranty of any kind, express or implied, including but not limited to warranties of merchantability, fitness for a particular purpose and non-infringement. To the maximum extent permitted by applicable law, the authors and contributors accept no liability for any direct, indirect, incidental or consequential damages, misuse, legal claims or consequences arising from the use of this software. Nothing in this notice constitutes legal advice.
- **Frequency lists (FrequencyWords):** frequency dictionaries derived from FrequencyWords are used under the Creative Commons Attribution-ShareAlike 4.0 International license (CC-BY-SA 4.0), with attribution to FrequencyWords. Pinned source commit `525f9b560de45753a5ea01069454e72e9aa541c6`:
  - `en`: SHA256 `5351ff405b1126ef555791dd4d9798a48e3e9a501a9fc481a9da957752cfb458`
  - `es`: SHA256 `dcff3ad4316192f4dc4ff7d26e637c6ff314ef1ca0f3f720c5649018a71056c0`
  Derived works from those lists are distributed under the same CC-BY-SA 4.0 license; this README keeps the attribution.
- **Domain lexicon and bigrams:** the domain-specific lexicon and command bigrams are dedicated to the public domain under CC0-1.0.
- **DAT metadata (libretro-database):** No-Intro and Redump DAT metadata is fetched at runtime from the libretro-database repository (https://github.com/libretro/libretro-database), pinned to commit `2e90a30e1d9c97d254d4a8cf1a73c0c92a33c6d8` in `data/dats.json`, under the Creative Commons Attribution-ShareAlike 4.0 International license (CC-BY-SA 4.0); upstream game-name and checksum databases are maintained by the No-Intro and Redump projects. Only metadata (names, regions, sizes, hashes) is downloaded; no ROM or BIOS content is distributed by this project.
- **Third-party libraries:** Rich under the MIT license; Pygments under BSD-2-Clause; markdown-it-py under MIT; mdurl under MIT. Exact versions and hashes are in `requirements.lock`.
- **Embedded font:** the canvas UI glyph bitmaps in `data/ui_font.bin` are pre-rendered from JetBrains Mono, distributed under the SIL Open Font License 1.1 (https://openfontlicense.org). The binary contains raster glyph data only in a compact `KRF2` zlib container (legacy `KRF1` and JSON are still accepted); font metrics load at startup and glyphs decode on demand, so the file itself, not the font, stays unbundled and the canvas imports quickly on the console.

## Verify on device

Run this list on the Anbernic RG40XX-H console running KNULLI. Results recorded on 2026-12-21 come from checks run on the console; unchecked items stay pending and are marked with their real result only after running them. `scripts/device_smoke.sh` covers the automatable subset without `pytest` or mandatory network (`--online` adds an optional real test); the rest is the manual checklist.

| # | Check on KNULLI | Expected result | Status |
|---|---|---|---|
| 1 | `rich` `Live` rendering in VaixTerm Scarab `013e685` with `-s 14` (64x28). | Stable panel with no flicker or ghosting; input, suggestions and help visible. If flicker appears, record it and evaluate a static renderer outside v1. | Pending |
| 2 | Keys with VaixTerm's OSK closed and `LANG=`/`LC_ALL=` empty. | D-pad, Start (CR), Select (TAB), East (`0x7f`) and North (space) behave as expected; West is unused; accented characters and the Spanish n with tilde display and process correctly. | Pending |
| 3 | App keyboard with the gamepad. | Start on an empty prompt opens it; D-pad navigates; Start types; Select cycles Letters, Accents, Symbols, Commands/Recents and Exit; East deletes; North inserts a space; a search can be typed and confirmed without VaixTerm's OSK. | Pending |
| 4 | Cancellation during an active operation (LLM and download/extraction). | Select or East (and Esc/Ctrl+C over SSH) return to the prompt, keep download `.part` + `.meta` for resume, remove extraction staging and leave no destination files; `pgrep 7zr` shows no live children. | Pending |
| 5 | SIGKILL of VaixTerm (Select+Start) mid-download or mid-extraction. | After reopening there are no corrupt files in `roms_root`; state parses; recent partials keep their deterministic `hash-filename` `.part` + `.meta` pair and remain up to 24 h (startup cleanup removes those older than `cleanup_max_age_h`), do not block the destination and are accounted for by the space check with the resumed bytes subtracted; a new attempt for the same URL/destination resumes from the recorded bytes; report whether an orphan `7z` remains. | Pending |
| 6 | Installation and bootstrap on the device. | `install_knulli.sh` copies to `/userdata/knulli-rom-agent`, installs `vendor/` online and offline without `pip` and creates the launcher in Tools (or Ports); `python3 main.py` runs on Python 3.12.8 with only `vendor/`; reinstalling does not erase `/userdata/system/knulli-rom-agent` or an edited `config.yaml`. | Partial (2026-12-21): remote `install_knulli.sh --host root@<console-ip>` completed with exit 0; it preserved `config.yaml`, wrote `config.yaml.new`, kept the up-to-date `vendor/`, verified `main.py --version`, installed the icon and Tools launcher and updated `gamelist.xml`. Fresh offline bootstrap and wipe/reinstall remain pending. |
| 7 | Real search and download on Internet Archive (for example Metal Gear Solid for PS1). | Candidates with region, size and checksum; redirect to `*.archive.org` accepted and `Range` working; MD5/SHA1 verified when present; clear rejection of disallowed hosts. | Pending |
| 8 | Systems, BIOS, `.m3u` and arcade. | Destination `/userdata/roms/segacd` (Sega CD); relative `.m3u` for multi-disc games without overwriting an existing one (deterministic suffix `Base (2).m3u`, never silent overwrite); BIOS warning from the manifest derived from `/userdata/bios/readme.txt` (adjust the manifest if the real readme differs); `.zip` for `fbneo`/`mame`/`neogeo` kept intact. | Pending |
| 9 | Space and exFAT. | With 4.4 GiB free and a 1 GiB reserve, a package that does not fit is rejected showing needed and free space; duplicates differing only in case are detected; `os.replace`/`fsync` work or degrade without error; names are visible over SMB. | Pending |
| 10 | Real `.7z` and memory. | `7zr` extracts a small `.7z`; if only `7z` exists, it works with `cwd` equal to the binary directory (`Path(which("7z")).resolve().parent`, `/usr/bin` on this device); a file larger than `max_7z_mb` (128 MiB) or without an extractor is rejected with an alternative; measure memory and time. | Pending |
| 11 | Real MiniMax endpoint. | SSE streaming with text, `thinking: "adaptive"` and `tool_use`; `max_tokens: 8192` and `effort: "low"` accepted; `thinking: "disabled"` documented and 400/422 fallback without `thinking`/`output_config`; `read_timeout_s`/`timeout_s`; latency and cost per turn; 401/429/5xx and timeout as specified; Select/East cancels the stream; local mode works without a key or network. | Partial (2026-12-21): a real MiniMax-M4 request from the console through `AnthropicCompatibleClient` streamed `thinking` + `text`, returned `stop_reason=end_turn`, usage and the reply `OK` in 0.8 s (`thinking: adaptive`, `effort: low`). `tool_use`, 400/422 fallback, 401/429/5xx, timeout and stream cancellation remain pending. |
| 12 | Physical/Bluetooth keyboard, SSH and Ports/Tools. | Arrows, Tab, Esc, Ctrl+C and accented text work; Ctrl+C at the prompt does not close the app; `/exit` restores the terminal; the launcher appears after updating gamelists or restarting EmulationStation and opens the fullscreen canvas UI; `python3 main.py --ui tui` starts the terminal UI over SSH. | Pending |
| 13 | Lifecycle. | `/history`, `/space` (even with nonexistent `state_dir`/`roms_root`), `/lang` and `--check` with fresh paths work on the device; the log rotates at 1 MiB with 2 backups and does not grow without bound; the instance lock (`flock` or `O_EXCL` fallback on exFAT/FUSE) prevents two instances and reclaims orphans only with a dead PID and after 24 h; uninstalling removes installation, launcher and state. | Pending |
| 14 | File dates and SMB. | `--check` and installation report real paths and space; files with Unicode or long names are saved and visible over SMB; `gamelist.xml` keeps other entries after `--restart`; an existing `config.yaml` is preserved and the new one stays as `config.yaml.new`. | Pending |
| 15 | Canvas UI launch from Tools on the 640x480 display. | The fullscreen SDL2 interface draws the cyberpunk canvas with the header, language and disk chips, the search-first home deck (title field, System dropdown and Search/History/Exit actions), footer button hints and no VaixTerm window; closing or exiting returns to EmulationStation and `launch.log` stays clean. | Passed (2026-12-21): launcher script ran fullscreen while EmulationStation was active; frame dump showed the rendered canvas; `/salir` exited with code 0 and `launch.log` was empty. |
| 16 | Canvas on-screen keyboard with the gamepad. | East (A) or Start on an empty prompt opens the 5-layer keyboard; D-pad moves, East types the highlighted key, South deletes and closes when empty, North inserts a space, West cycles layers, L1/R1 move to the previous/next layer (Letters/Accents/Symbols/Commands/Recents/Exit), Select jumps to Commands/Recents inside the keyboard, the Exit layer has Exit app, the on-screen Enter cell or Start sends the query and closes the keyboard. | Partial (2026-12-21): SDL key injection typed and sent text on the console; frame dumps captured the home, selection, confirmation, busy and result screens. Layer, Enter and face-button actions are covered by unit tests; physical gamepad press pending. |
| 17 | Candidate selection on the canvas. | D-pad up/down moves the highlight through all search candidates (including 6 or more with scrolling); the right panel updates the ROM system code, full system name, region, size, file, folder and source; East opens confirmation, South in confirmation returns to the same candidate list with the previous option focused and without researching, and South in the list returns to the prompt. | Passed (2026-12-21): a real Internet Archive search returned 2 candidates on the console; up/down actions moved the highlight, the right panel showed SNES / Super Nintendo Entertainment System with region, size, file, folder and source, and scrolling was checked by tests. |
| 18 | Confirmation and download progress. | Confirmation shows title, system, destination, free/remaining space and warnings; East confirms, South cancels and nothing downloads without confirmation; the progress screen shows percent, received/total, speed, ETA, an animated bar with a moving sheen and a moving trace, and South cancels and keeps the partial for resume. | Partial (2026-12-21): real download saved `Super Mario World (USA).sfc` (524288 bytes) to the temporary console folder with a localized confirmation warning, no `.part` files, 1 history record and the busy screen rendered; progress numeric fields and clock-driven bar/trace animation are covered by unit tests. Cancellation keeping the `.part` + `.meta` partial for resume is covered by unit tests and remains pending on device (see row 33). |
| 19 | Exit from the canvas UI. | Home Exit action or A -> Exit layer -> Exit app (or keyboard Select -> Commands/Recents -> Exit -> Start) releases the instance lock and SDL2 window, leaves EmulationStation visible again and no Python or SDL child process remains. | Partial (2026-12-21): `/salir` and Enter exited with code 0 while EmulationStation stayed running and no app process remained; the home Exit action and direct Exit app cell are covered by tests. |
| 20 | Search-first canvas home and system dropdown. | Type `1943` and press Start without a verb: the local search runs with All consoles as the default scope (or Auto when selected -> FBNeo), shows the animated busy panel while waiting and then the candidates (no LLM call); the header rule stays static. Select opens the System dropdown with All consoles, Auto, grouped common systems and Browse all systems; choosing MAME overrides the global scope for the next search; an ambiguous title under Auto opens the suggestion dropdown and continues with the chosen system. | Partial (2026-12-21): the previous build verified typing only `1943` and pressing Enter on the console (3 FBNeo candidates, busy search animation, static header, dropdown navigation, manual override and ambiguous-title selection); the updated All-consoles default and grouped selection are covered by unit tests and a live Internet Archive query, with installation on the console pending. |
| 21 | Animated startup loading screen, static header rule and connectivity check on the canvas. | The SDL2 window opens early with the localized animated loading screen (title, large ECG monitor, spinner, comet bar, stage text), the header rule stays static, an HTTPS probe of `archive.org` runs at startup, and a failed probe opens the offline warning panel without leaving a black screen. | Partial (2026-12-21): the installed Tools launcher over real SDL rendered its first frame at ~0.94 s and 38 frames in 4.8 s (continuous splash animation ~9.5 fps during worker initialization) ending on the home screen, zero bytes in `launch.log`, the header-only redraw measured 11.4 ms on the device, and the real `archive.org` probe returned HTTP 200 in 661 ms. The offline warning path was verified on the device with an injected failing probe; cutting real WiFi and physical gamepad input remain pending. The top header animation was removed afterwards: no ECG trace is drawn or redrawn under the header, the idle prompt no longer refreshes animation frames, and the earlier header-only redraw measurement (11.4 ms) is from the previous animated build. |
| 22 | Improved Internet Archive search with No-Intro/Redump DAT verification. | Quoted field queries with `mediatype:software` return relevant candidates faster; DAT metadata is fetched on demand to `state_dir/dats`, refreshed by age and bounded; a matching candidate shows the localized DAT verified badge/canonical name and keeps its canonical filename; installed duplicates warn without flagging another disc; fine-grained progress animates; DAT errors or offline states fall back without blocking. | Partial (2026-12-21): on the console with the installed build, `Super Mario World` (SNES) returned 2 candidates in 11.2 s with no warnings, the `Super Mario World (USA).sfc` candidate verified and canonicalized against No-Intro, and `dats/snes.dat` (880,732 bytes) was written to exFAT; `Metal Gear Solid` (PSX) returned 3 relevant candidates (`Metal Gear Solid (USA) (Disc 1).cue`, `(Disc 2).cue` and the Pilot Disk) in 27.3 s with `dats/psx.dat` (3,945,098 bytes) and no warnings. The installed launcher rendered its first frame in 985 ms and 38 frames in 3.8 s with zero bytes in `launch.log`, and EmulationStation stayed running. Visual badge/installed-warning rendering on the 640x480 screen and a real duplicate-warning download remain pending. |
| 23 | Confirmation back navigation, static header and installer restart. | Cancelling the confirmation with South (B) returns to the same candidate list without repeating the search, keeps the previous selection focused and allows picking another version or reconfirming the same one; no ECG animation is drawn under the header and the idle prompt stays static; reinstalling over SSH leaves EmulationStation stable after the session ends. | Partial (2026-12-21): on the console the installed launcher rendered its first frame in 1,389 ms, produced 32 frames by 2.5 s and 34 by 4.5 s (the idle home screen stops generating frames; the header rule is static) with zero bytes in `launch.log`; the SDL end-to-end and unit tests cover cancelling confirmation back to the same candidate list, keeping the previous option focused, reconfirming the same candidate and not repeating the search. The installer now restarts EmulationStation with stdin/stdout/stderr redirected to `/dev/null`, and a reinstall over SSH left the ES process alive and unchanged across the session close. Visual verification of the new navigation on the physical 640x480 screen remains pending. |
| 24 | Platform-aware search filtering. | Searching `commando` with Auto/FBNeo returns arcade sets (for example `commsega.zip`, `commando.zip`), forcing C64 returns C64 files (`.d64`/`.tap`), and Windows PC (`commando04.zip` from `Commando (2004)`) or Apple II (`Commando (4am crack).zip`) items are not offered for FBNeo or C64. | Passed (2026-12-21): with the installed build on the console, searching `commando` for FBNeo (6.97 s, no warnings) returned arcade sets including `commsega.zip` and `commando.zip`, and forcing C64 (14.03 s, no warnings) returned C64 `.d64`/`.tap` files; the Windows `Commando (2004)` zip and Apple II `Commando (4am crack)` zip were excluded. The `commando04.zip` previously downloaded to `/userdata/roms/fbneo/` is a Windows game archive (`commando.exe`, DLLs and music), not an FBNeo ROM set, so FBNeo/EmulationStation does not list it. |
| 25 | Ten-console search/selection matrix and eight-candidate default. | With the default `ui.max_results: 8`, searches on snes, nes, gb, gbc, gba, n64, megadrive, mastersystem, psx and psp return only compatible candidates (allowed extension, requested system, platform markers) up to eight when Internet Archive has them; cross-platform leaks (PS2 ISO in PSX, GBC hack or Operating System zip in GB, PC/Wii U/Dreamcast port in N64, `neogeo.zip` in FBNeo) are rejected; SDL/TUI selection scrolls to option 8 and cancelling confirmation keeps that option focused without researching. | Passed (2026-12-21): real Internet Archive tests on the ten consoles returned snes 7, nes 8 (10 found), gb 1, gbc 8, gba 7, n64 8, megadrive 8, mastersystem 8 (9 found), psx 4 and psp 3 compatible candidates, all with the requested system and an allowed extension and no cross-platform leaks; regression searches returned fbneo 5 (no `neogeo.zip`) and c64 8 (10 found). Less than eight candidates on some systems reflects Internet Archive availability after filtering, not the cap. `Crisis Core Final Fantasy VII` detects as psp (0.935), `Alex Kidd in Miracle World` as mastersystem (0.935), `Metal Gear Solid` as psx (0.825) and `Commando` as fbneo (0.715). The suite has 1418 tests, including `tests/test_search_matrix.py`, `tests/test_all_consoles_search.py`, platform-leak cases and grouped SDL/TUI selection, scroll, confirmation-back and geometry tests. On the console, `device_smoke` passed and the installed build with `ui.max_results: 8` returned 8 compatible N64 candidates (no PC/Wii U/Dreamcast port), 8 PSX candidates (no PS2 ISO) and 1 valid GB candidate (no GBC hack or Operating System zip); detection returned `Crisis Core Final Fantasy VII` -> psp (0.935), `Alex Kidd in Miracle World` -> mastersystem (0.935) and `Commando` -> fbneo (0.715). |
| 26 | All-console search by default and grouped results. | `All consoles` is the default scope; an unqualified search returns up to eight candidates split round-robin across multiple consoles and grouped by system with a sticky console rail in SDL and section headers in TUI; Auto searches one detected system, a manual choice and explicit text override the global scope, pasted URLs resolve a concrete system, and all-console filtering rejects PC/Android/NES leaks and unverified containers. | Partial (2026-12-21): network-free backend and UI tests pass (1418 total); the updated build was installed on the console (preserving `config.yaml`, writing `config.yaml.new`, skipping bootstrap) and a live Internet Archive all-console query for `commando` returned 8 grouped candidates in 7.8 s with no warnings across FBNeo, DOS, Amiga 500, Flash, ZX Spectrum, Apple II and C64, with no PC/Android/NES leaks, while EmulationStation stayed alive; explicit `snes` no longer returned the PC/Android/NES examples (one untagged fallback candidate remains). Visual gamepad verification of the grouped rail on the 640x480 console screen remains pending. |
| 27 | Settings menu from the canvas home screen with the gamepad. | Superseded by item 29: the M1 checklist covered the original eight rows; the current settings menu shows ten value rows and six actions (16 rows in total) with the full current expected result listed in item 29. | Pending |
| 28 | Theme switching, settings persistence and preview rendering on the console. | Selecting each of the six themes (Cyberpunk, Matrix, Amber CRT, Synthwave, Game Boy, Knulli) repaints the screen immediately; menu changes persist in `<state_dir>/settings.json`; `--dry-run` and `--no-settings` keep changes in memory only with the read-only status line and refuse all six settings actions; Restore defaults removes the overrides; `--preview DIR` writes ten `NN-<screen>.ppm` and `.png` frames without opening SDL. | Pending |
| 29 | Full M3 settings menu on the canvas. | Settings shows ten value rows and six actions (Run diagnostics, Export report, Clear download history, Clear learned words, Discard partial downloads, Restore defaults); D-pad moves, Left/Right changes values, East (A) activates, South (B) closes, L1/R1 pages by eight rows; destructive actions confirm with Cancel focused; diagnostics and report export show a cancellable busy screen and report results on the status line. | Pending |
| 30 | Header clock and battery chips. | Show clock and Show battery are off by default; enabling them draws the clock (`HH:mm`, 12-hour with AM/PM in English) and the battery percent with icon in the header; battery colors are lime while charging, red at 15 % or less and amber at 30 % or less; the battery is read at most every 30 s from `/sys/class/power_supply` entries whose `type` is `Battery`; chips hide when they would collide with the tagline and a missing or malformed supply hides the battery chip without errors. | Pending |
| 31 | Idle exit warning and auto-exit. | Idle exit offers Never, 1, 5, 10 and 30 minutes (default 5 minutes); the last 20 s show `Exiting in {seconds} s. Press any button to stay.` and any input resets the timer; the app never exits while busy or during the startup splash; at zero it exits through the normal teardown; the terminal UI has no idle exit. | Pending |
| 32 | Diagnostics panel, report export and input log. | Run diagnostics opens a scrollable panel with every check (Python, directories, free space, network, model API host, API key, tools, dictionaries, language, battery, partial downloads, settings file, theme contrast) and can be cancelled; Export report writes `<state_dir>/diagnostics-<UTC>.txt` atomically under 256 KiB with the API key redacted and shows the file name or the cancelled status; `KNULLI_ROM_AGENT_INPUT_LOG=1` appends raw SDL events and actions to `<state_dir>/input.log` (stderr in `--dry-run` or without a state directory) with characters logged only as `char`. | Pending |
| 33 | Resumable downloads across attempts and sessions. | Start a download, cancel it or stop mid-transfer, and inspect `<state_dir>/tmp`: the deterministic `<hash>-<filename>.part` and its `.meta` remain; the next confirmation for the same URL/destination shows `resume.available` with the percentage and subtracts bytes already on disk from the space check; a server 206 with matching `If-Range` and response validator resumes from the recorded bytes, mismatched or missing validators and weak ETags restart from zero, a 200 restarts from zero and resets the stored validator and a coherent 416 with the matching total completes. A terminal/integrity failure (blocked host, 401/403/404, incoherent 416, bad magic, checksum/size mismatch, empty file, too large) deletes both; partials older than `download.cleanup_max_age_h` are removed at startup by `cleanup_stale_partials`; Settings -> Discard partial downloads removes the rest after confirmation; `--dry-run` writes nothing. | Pending |
| 34 | History actions on the canvas. | History (and `/history`) opens the selectable panel; D-pad Up/Down moves, L1/R1 pages, East opens the menu with Download again, Delete from history and Cancel, South closes; Delete from history asks `history.confirm_delete` with Cancel focused and removes only that record from `history.json` (the ROM file stays); Download again closes the panel and goes through the normal confirmation, provenance registration and approval gate (a cancelled confirmation records nothing); an invalid URL or system shows `history.error_redownload`; the terminal UI history stays read-only. | Pending |
