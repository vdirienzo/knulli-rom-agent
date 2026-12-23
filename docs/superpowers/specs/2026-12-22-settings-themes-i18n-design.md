# Settings menu, themes and six languages: design

Date: 2026-12-22. Status: implemented (milestones M1 to M4; device verification
of the M3 and M4 checks remains pending on the console). The product owner asked
for a settings menu driven by the gamepad (not commands), the color themes of
`roms-dashboard`, four new interface languages (French, German, Italian,
Brazilian Portuguese) and the ideas of the sibling app, with every decision
grounded in the current state of the art.

Four parallel investigations backed this design: a gap analysis of this
repository, a feature and pattern inventory of `roms-dashboard`, and two
state-of-the-art briefs (localization; settings, accessibility and downloads).
Device facts were read from the console at `KNULLI_HOST` (Batocera.linux 42,
kernel 4.9.170 aarch64, Python 3.12.8, `LANG`/`LC_ALL`/`LC_MESSAGES`/`LANGUAGE`
empty, timezone `America/Buenos_Aires`, `/sys/class/power_supply/axp2202-battery`
with `capacity`/`status`/`health` and `axp2202-usb`, `/userdata` 97 % used).

## 1. Goal

Configure the app from the console with the gamepad, in the user's language and
theme, without typing commands and without editing `config.yaml`; make the two
console apps feel like one suite; and stop losing long downloads.

## 2. Scope

### In scope

- **M1**: settings store, settings screen, six themes, `--preview`.
- **M2**: French, German, Italian, Brazilian Portuguese; localized numbers,
  sizes, percentages and dates; plurals; font glyphs; pan-European accents layer.
- **M3**: battery chip, clock chip, idle exit, diagnostics with report export,
  maintenance actions (clear history, clear learned words, restore defaults).
- **M4**: resumable downloads across attempts and sessions; history actions
  (download again, delete entry).

### Out of scope

- Download queue (conflicts with the single-flight `OperationRunner`).
- A settings menu in the terminal UI; it keeps its commands. `/lang` is extended
  to the six languages and stays session-only.
- Natural-language data (`data/keywords.json`) for the new languages.
- Localized slash-command names; translated system display names; a first-run
  language picker.
- `bg_scan`, reduce-motion and UI-scale settings.
- Writing `config.yaml` from the app.

## 3. Decisions

| Topic | Decision | Basis |
|---|---|---|
| Language tags | `en`, `es`, `fr`, `de`, `it`, `pt-BR`; `pt`, `pt_BR`, `pt-PT` map to `pt-BR` | RFC 5646; CLDR likely subtags |
| Initial language | `LANGUAGE` > `LC_ALL` > `LC_MESSAGES` > `LANG`, empty values skipped; `C`/`POSIX`/unset keep the Spanish fallback | GNU gettext; POSIX; device has no locale |
| Automatic language switch | Removed. The language is explicit and persisted | W3C "Strings on the Web": metadata, not heuristics; ROM titles are single words |
| Plurals | Table-driven `one`/`other`; `fr` and `pt-BR` treat 0 as singular; CLDR `many` not implemented | CLDR plural rules |
| Numbers | Hand-rolled tables; never `locale.setlocale`; `es`/`it` do not group four-digit numbers; non-breaking space before `%` in `es`, `fr`, `de` | CLDR/LDML; musl has only `C.UTF-8` |
| French spaces | U+00A0 instead of U+202F, which JetBrains Mono lacks | French typographic practice accepts the substitution |
| Dates | Numeric, short; 24-hour clock, 12-hour for `en` | CLDR |
| Byte units | IEC kept (`KiB`, `MiB`, `GiB`); French uses `Kio`, `Mio`, `Gio`; unit symbols live in the catalog | French usage |
| Register | `de`: impersonal/imperative; `fr`: imperative or `vous`, never `tu`; `it`: `tu`; `pt-BR`: `você`; `es`: voseo | Mozilla style guides |
| Catalog format | JSON stays; a stdlib validator enforces parity, placeholders, glyphs, widths, forbidden characters, NFC | Zero runtime migration |
| Translations | Machine first drafts, validated, flagged for native review | — |
| Persistence | `config.yaml` stays read-only for the app; `settings.json` in the state dir, versioned, atomic | YAML 1.2.2: comments are not part of the data model |
| Precedence | defaults < `config.yaml` < `settings.json` < CLI flags | Convention; documented in README |
| Settings UX | Sub-screen, rows of 36 px, left/right changes the value, apply and persist immediately, confirmation only for destructive actions with Cancel focused | Android TV, Apple HIG |
| Accessibility | 4.5:1 text, 3:1 components and focus, 2 px focus ring plus fill, never color alone | WCAG 2.2 |
| Themes | Six palettes, same role names, no `bg_scan`; default look byte-identical | Pixel contracts in `tests/test_sdl_ui.py` |
| Chips | Battery and clock off by default, same as `roms-dashboard`; battery read every 30 s | Kernel power-supply documentation |
| Idle exit | 0/1/5/10/30 min, default 5 min, never while busy, 20 s warning | WCAG 2.2 SC 2.2.1 |
| Resume | One stream, stable `.part` name, sidecar metadata, strong `ETag` with `If-Range`, keep on cancel, explicit discard | RFC 9110 |
| Accents layer | 26 glyphs at 7 columns | Measured: 4 columns overflow above 16 glyphs |

## 3.1 Answers to the builder check

A fresh reviewer read this document against the code and asked twelve questions.
None needs the product owner; the answers below are decisions.

1. **Font rebuild.** The toolchain that produced `data/ui_font.bin` is unknown, so
   a byte-identical full rebuild cannot be guaranteed. `tools/gen_font.py`
   therefore **appends**: it parses the existing `KRF2` container, copies every
   stored glyph record unchanged, rasterizes only the new codepoints and writes
   the container again. It calibrates its rasterization by re-rasterizing a
   sample of existing glyphs and reports how many match; a mismatch is a warning,
   not a failure. The test asserts that every pre-existing glyph is byte-identical
   after the append and that the new glyphs exist at the five sizes.
2. **Flags and the menu in one session.** A flag is a one-run override: it sets
   the effective value and is never written. A row shows the effective value.
   Changing a row that a flag fixes applies the change for the session and
   persists it; the next run with the same flag shows the flag value again. The
   controller keeps `file_cfg` (config.yaml only) and `cli_overrides` separately:
   the effective configuration is
   `apply_overrides(apply_settings(file_cfg, settings), cli_overrides)`, and
   restore defaults empties `settings` and re-applies that formula.
3. **Accents layer.** One fixed pan-European layer of 26 glyphs, `á` included:
   `á à â ä ã ç é è ê ë í ì î ï ñ ó ò ô ö õ ú ù û ü ß œ`. It does not depend on the
   interface language.
4. **Read-only modes** (`--dry-run`, `--no-settings`). The store never writes. The
   menu opens, values change in memory, and the status line shows
   `settings.status_read_only`. All six settings actions (diagnostics, export
   report, clear history, clear learned words, discard partials, restore
   defaults) are refused with `settings.status_read_only_action`. `--preview`
   reads the settings file like a normal run and writes nothing.
5. **Discard partial downloads.** A sixteenth settings row, the last action before
   restore defaults; `ACTION_KEYS` has six entries.
6. **Failures and partials.** A download that ends on a transient error (network,
   timeout, 408/429/5xx after the last attempt) or on a full disk keeps its
   `.part` and `.meta` for a later attempt. A download that ends on an integrity
   or terminal error (checksum mismatch after the one restart, size mismatch,
   401/403/404/410, incoherent 416, failed magic check, blocked host) deletes
   them. The free-space check subtracts the bytes already on disk.
7. **Download again.** It re-runs the normal pipeline from the stored
   `source_url`: metadata fetch and validation, `prepare_download`, the usual
   confirmation with its collision handling, then `execute_download`. The stored
   `md5`, when present, is an expected hash. A URL that is no longer allowed or
   valid shows `history.error_redownload`.
8. **Idle exit and modals.** The timer runs in the prompt loop and in every modal
   loop; it pauses while busy and during the startup splash. The warning banner
   is drawn over any screen. The terminal UI has no idle exit.
9. **`--check` and diagnostics.** `--check` is unchanged and stays config-only; it
   does not read `settings.json`. The diagnostics panel rows are exactly the
   `diagnostics.check.*` keys of Appendix A. `resolve_initial_language` keeps its
   `(language, fixed)` tuple so the `--check` output does not change.
10. **Lexicon and dictionaries.** M2 ships none for the new languages; the
    predictor degrades to no suggestions with a warning. The policy allowance
    covers `i18n/*.json` only.
11. **Per-row reset.** The menu has no per-row reset; only restore defaults clears
    overrides. A row whose effective value is outside its choices shows that value
    and offers it as the first choice.
12. **Input log.** `KNULLI_ROM_AGENT_INPUT_LOG=1` appends one line per raw SDL
    event and per resolved action to `<state_dir>/input.log` (stderr when the state
    directory is unavailable). Typed characters are logged as `char`, never as
    text. It ships with M3.

## 4. Architecture

New modules:

- `core/settings.py`: constants, `Settings`, load/save/clear, `apply_settings`.
- `core/settings_controller.py`: live application and persistence for the menu.
- `core/power.py`: battery reader (sysfs, never raises).
- `core/diagnostics.py`: self-test and redacted report.
- `i18n/format.py`: number, size, percent, date and plural helpers.
- `ui/settings_view.py`: canvas drawing of the settings screen (no `rich`).
- `tools/gen_font.py`: font generator (Pillow, development machine only).
- `scripts/check_i18n.py`: catalog validator (stdlib only).

Changed modules: `core/config.py`, `core/app.py`, `core/state.py`, `core/commands.py`,
`core/preflight.py`, `i18n/__init__.py`, `i18n/*.json`, `utils/text.py`,
`ui/theme.py`, `ui/sdl_ui.py`, `ui/sdl_views.py`, `ui/keyboard.py`, `ui/sdl.py`,
`ui/canvas.py`, `ui/input.py`, `main.py`, `agent.py`, `tools/download.py`,
`README.md`, tests.

Dependencies point one way: `core/settings.py` imports the language list from
`i18n` and the theme list from `ui.theme`; `i18n` and `ui.theme` do not import
`core.settings`.

### 4.1 Settings store (`core/settings.py`)

```python
SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"
SETTINGS_ENV_VAR = "KNULLI_ROM_AGENT_SETTINGS"
IDLE_TIMEOUTS = (0, 60, 300, 600, 1800)
DEFAULT_IDLE_TIMEOUT = 300
LARGE_FILE_CHOICES = (128, 256, 512, 1024, 2048, 4096, 8192)
MAX_RESULTS_RANGE = (1, 8)

@dataclass
class Settings:
    language: str | None = None          # None | "auto" | tag
    theme: str | None = None             # None | theme name
    max_results: int | None = None       # 1..8
    preferred_region: str | None = None  # None | canonical region name
    predictor: bool | None = None
    dats_enabled: bool | None = None
    large_file_mb: int | None = None
    show_battery: bool | None = None
    show_clock: bool | None = None
    idle_timeout: int | None = None      # seconds, in IDLE_TIMEOUTS

class SettingsError(Exception): ...

def default_settings_path(state_dir) -> Path
def load_settings(path) -> tuple[Settings, list[str]]   # never raises
def save_settings(path, settings) -> None               # atomic; SettingsError on OSError
def clear_settings(path) -> None                        # removes the file if present
def apply_settings(cfg, settings) -> Any                # dataclasses.replace
```

- `None` means "no override": the `config.yaml` value, or the code default, applies.
- File shape: `{"version": 1, "theme": "matrix", ...}` with only the keys that are
  set, sorted keys, two-space indent, trailing newline.
- Load: missing file, unreadable file, invalid JSON, wrong types, unknown keys,
  unknown language or theme, or `version` newer than supported all yield the
  defaults for the affected fields plus a warning string. A file that cannot be
  parsed is moved aside to `settings.json.corrupt-<UTC stamp>` when the store is
  writable. Loading never creates the directory.
- Save: temporary file in the same directory, `flush`, `fsync`, `os.replace`,
  `fsync` of the directory. When every field is `None` the file is removed
  instead of written.
- `apply_settings`: `preferred_region` R becomes `(R,) + tuple(x for x in
  cfg.ui.preferred_regions if x != R)`.
- Read-only mode (used by `--dry-run` and `--no-settings`): nothing is written,
  nothing is quarantined, nothing is created.

### 4.2 Precedence and startup

`main.py` resolves in this order:

1. `load_config(path)` with path overrides only.
2. Settings path: `--settings PATH`, else `KNULLI_ROM_AGENT_SETTINGS`, else
   `<effective state_dir>/settings.json`; `--no-settings` skips 2 to 4.
3. `load_settings`.
4. `apply_settings(cfg, settings)`.
5. `apply_overrides(cfg, overrides)` for `--lang`, `--color`, `--no-predictor`
   (new function in `core/config.py`, split out of `_build_config`).

### 4.3 Settings controller (`core/settings_controller.py`)

```python
class SettingsController:
    ROW_KEYS = ("language", "theme", "max_results", "region", "predictor", "dats",
                "large_file_mb", "show_battery", "show_clock", "idle_timeout")
    ACTION_KEYS = ("diagnostics", "export_report", "clear_history",
                   "clear_lexicon", "discard_partials", "restore_defaults")

    def __init__(self, *, file_cfg, cli_overrides, settings, settings_path,
                 read_only, translator, ui, cfg_sink, predictor_factory=None,
                 dat_store=None, state_store=None, diagnostics_runner=None): ...

    def rows(self) -> list[tuple[str, str]]        # (key, kind) of the rows this build offers
    def get(self, key: str) -> Any                 # effective value
    def choices(self, key: str) -> list[tuple[Any, str]]
    def set(self, key: str, value: Any) -> None    # apply live, then persist
    def perform(self, action: str) -> None         # runs or schedules the action
```

`kind` is one of `choice`, `stepper`, `toggle`, `action`. A build offers only
the rows whose effects exist: M1 offers the seven value rows from `language` to
`large_file_mb` plus `restore_defaults`. `cfg_sink(new_cfg)` replaces the
configuration in every holder.

- `set` applies the live effect first, then saves. On `SettingsError` the value
  stays applied in memory and the error is re-raised so the screen shows it; the
  next successful change or the closing of the screen retries the save.
- Live effects:

| Key | Effect |
|---|---|
| `language` | `auto` re-resolves from the environment; a tag calls `translator.set_language` and updates the predictor language |
| `theme` | `ui.set_theme(name)` |
| `max_results`, `region`, `large_file_mb` | new `AppConfig` through `replace`, pushed to every holder of `cfg` |
| `predictor` | on: build a `Predictor` through the app's factory and call `ui.set_predictor`; off: `ui.set_predictor(None)` |
| `dats` | `dat_store.set_enabled(value)`, which also drops the cached indexes |
| `show_battery`, `show_clock` | `ui.set_chips(...)` |
| `idle_timeout` | `ui.set_idle_timeout(value)` |

- `perform`: `diagnostics` runs the self-test on the `OperationRunner` and opens
  the results panel; `export_report` writes the redacted report; `clear_history`
  and `clear_lexicon` call new `StateStore` methods; `restore_defaults` clears the
  file, empties the in-memory `Settings` and re-applies every live effect from the
  base configuration.
- The controller keeps `base_cfg` (after `config.yaml` and CLI overrides, before
  settings) so that restore and re-apply are exact.

### 4.4 UI contract

`SdlUI` gains: `settings_controller`, `settings_open`, `open_settings()`,
`close_settings()`, `theme_name`, `set_theme(name)`, `set_chips(battery, clock)`,
`battery`, `clock_text`, `set_idle_timeout(seconds)`, `show_diagnostics(rows)`.
With `settings_controller is None` the home screen keeps three actions.

## 5. Settings screen (canvas)

- **Entry**: a fourth home action, `canvas.home.settings`, placed after Exit so
  that every existing input sequence keeps its meaning: reaching Exit takes the
  same presses as before. Labels stay at 12 characters or fewer so that four
  buttons (147 px each, 123 px of text) never truncate.
- **Panel**: `x=14, y=78, w=612, h=344`, title `settings.title` in bold, a
  divider under it, a status line at the bottom.
- **Rows**: 36 px high, eight visible, the window follows the focus, a scrollbar
  on the right. The selected row has a `panel_alt` fill, a 3 px cyan bar on the
  left and a bold `text` label. Unselected rows use `row_text`.
- **Row types**: choice (value between two triangles), stepper (same look),
  toggle (`settings.on` / `settings.off` chip, green or muted), action (right
  triangle).
- **Rows** (in order): language, theme, results per search, preferred region,
  autocomplete, DAT verification, large file warning, show battery, show clock,
  idle exit, run diagnostics, export report, clear download history, clear
  learned words, discard partial downloads, restore defaults.
- **Values**: language shows `settings.language_auto` or the endonym; theme shows
  the theme label; results show the number; region shows the canonical name;
  large file shows a localized size; idle shows `settings.idle_never` or
  `settings.idle_minutes`.
- **Controls**:
  - Up/Down move (clamped, no wrap). L1/R1 page by eight rows.
  - Left/Right change the value: choice cycles with wrap, stepper steps and
    clamps, toggle flips, action ignores.
  - A flips a toggle, opens the dropdown of a choice, performs an action.
  - B closes the screen.
- **Dropdown**: centered panel at most 360 px wide, at most eight visible
  options, current value highlighted. Up/Down/Left/Right move with wrap, L1/R1
  page, A selects, B cancels.
- **Confirmation** (destructive actions only): centered panel with the question
  and two buttons, Cancel on the left and focused by default. Left/Right/Up/Down
  move, A activates, B cancels.
- **Status line**: save error in red, action results in green, otherwise empty.
- **Hints**: Move, Change, Select, Back, Page.
- **Keyboard**: arrows, Enter, Backspace/Esc, PageUp/PageDown. `ui/input.py`
  gains `page_up` and `page_down`, mapped to `prev_view` and `next_view`.
- **Dispatch**: the screen is added to `render_ui`, `handle_action`,
  `modal_active`, `_close_modals`, `_request_quit`, `set_busy` and the guards of
  `open_keyboard`, `open_selection` and `_open_confirmation`. It cannot open
  while busy.

## 6. Themes

- `ui/theme.py`: `Theme` gains `name`; `THEMES` holds the six palettes of
  `roms-dashboard` in this order: `cyberpunk`, `matrix`, `amber_crt`,
  `synthwave`, `game_boy`, `knulli`; `THEME_NAMES`, `THEME_LABELS` (untranslated),
  `DEFAULT_THEME = "cyberpunk"`, `get_theme(name)`. The derived `*_dim` ratios
  stay as they are. `bg_scan` is not added.
- `render_ui` and the startup animation take the theme from `ui.theme_name`.
- `set_theme` clears the frame and startup caches, clears the canvas text-blend
  cache and marks the frame dirty.
- Tests: every palette complete and distinct; contrast thresholds (text on bg at
  least 7:1, muted 4.5:1, faint 3:1, each accent 3:1 on bg and on `panel_deep`)
  with the WCAG relative-luminance formula; `get_theme` fallback; the default
  frame of the home screen matches a pinned hash so the default look cannot
  change silently.

## 7. Languages

- `i18n/__init__.py`: `SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "it",
  "pt-BR")`, `LANGUAGE_NAMES` (endonyms, untranslated), `normalize_language_tag`,
  `resolve_initial_language` with the environment order above. `Translator`
  loads catalogs lazily, accepts `set_language(tag)` and `set_language("auto")`,
  and falls back exact tag, base language, English, key. `tn(key, count, **kw)`
  selects `key.one` or `key.other`. The automatic switch and its helpers are
  removed.
- `i18n/format.py`: `format_int`, `format_decimal`, `format_size`, `format_percent`,
  `format_mb`, `format_speed`, `format_date`, `format_time`, `plural_category`.
- `utils/text.py`: `human_size(n, lang="en")` delegates to `format_size`.
- Catalogs: `i18n/fr.json`, `i18n/de.json`, `i18n/it.json`, `i18n/pt-BR.json`, same
  keys and placeholders as `en.json`. Appendix A lists the new keys, Appendix B
  the keys whose text changes, Appendix C the rules for translators.
- `scripts/check_i18n.py`: key parity, placeholder parity, no empty values,
  glyph coverage at every font size, forbidden characters, NFC, plural
  completeness, width budgets, no stray braces, UTF-8 without BOM. Exit code 1
  on any failure.
- `core/commands.py`: `/lang` accepts `auto` and the six tags.
- `core/config.py`: the `ui.language` enum and the `--lang` override derive from
  `SUPPORTED_LANGUAGES`.
- `agent.py`: the system prompt no longer names two languages.
- `core/app.py`: the automatic-switch call is removed.
- Font: `tools/gen_font.py` appends to `data/ui_font.bin` (section 3.1, item 1):
  every stored glyph record is copied unchanged and U+2018, U+2019, U+201A,
  U+201C, U+201D, U+201E, U+2039, U+203A and U+1E9E are rasterized from JetBrains
  Mono and added at the five sizes. `data/ui_font.OFL.txt` carries the license.
  U+202F is not added.
- Accents layer: one fixed set of 26 glyphs at seven columns per row:
  `á à â ä ã ç é è ê ë í ì î ï ñ ó ò ô ö õ ú ù û ü ß œ`.

## 8. Header chips

- Chips are drawn right to left: language, disk, clock, battery. A chip is drawn
  only when its left edge is at least 8 px right of the tagline.
- Battery: 14x8 outline, 2x4 nub, proportional fill, then `{percent}%`; lime
  while charging, red at 15 % or less, amber at 30 % or less, otherwise text.
  The reader picks the supply whose `type` is `Battery`, tolerates every failure
  and returns `None`, which hides the chip.
- Clock: `HH:mm` in the small font, muted; `en` uses 12-hour with U+00A0 before
  AM/PM.
- Sampling: battery at most every 30 s and only when enabled; the clock is
  redrawn only when its text changes. A hidden chip is never sampled.

## 9. Idle exit

- `last_input` uses `time.monotonic()` and is updated by every action and key.
- The timer runs only when the app is not busy and the startup splash is over.
- With 20 s or less remaining, a banner shows `idle.warning` and the frame is
  redrawn once per second; any input cancels.
- At zero the app calls `_request_quit()`, which runs the normal teardown.

## 10. Diagnostics and report

- `core/preflight.py` exposes its checks as functions that take an effective
  `AppConfig`; `--check` keeps its current output and exit codes.
- `core/diagnostics.py` runs the same checks plus battery, partial downloads,
  settings file and theme contrast on the worker, with a cancel callback.
- The report contains versions, platform, the effective configuration from a
  fixed allowlist with secrets redacted (`llm.api_key` is `***REDACTED***`), the
  API key presence and source (never the value), the settings file source
  (`defaults` or the settings file), the check results, the power snapshot and
  the last 200 log lines. It does not include per-value provenance for every
  key. It is written atomically to `<state_dir>/diagnostics-<UTC>.txt`, capped
  at 256 KiB.

## 11. Resumable downloads

- The temporary name becomes `temp_dir / f"{sha256(url + NUL + destination)[:16]}-{filename}"`.
- A `.part` with a valid `.meta` whose URL, expected size and validator match is
  resumed; otherwise it is discarded.
- Cancel and exit keep the `.part` and `.meta`. The stale sweeper still removes
  partials older than `download.cleanup_max_age_h`.
- The confirmation shows `resume.available` when a partial exists.
- A maintenance action `resume.discard` removes every partial after a
  confirmation.

## 12. History actions

- The history panel becomes selectable: Up/Down move a cursor, A opens a small
  menu with `history.action_redownload`, `history.action_delete` and
  `history.action_cancel`.
- Delete removes the record only, never the ROM file, after a confirmation.
- Download again uses the stored title, filename, size and `md5` as plan metadata/expected hash and builds a fresh plan from `source_url` and `system`; it goes through the normal confirmation; a record without a usable URL shows
  `history.error_redownload`.

## 13. Command line

- `--theme NAME`: one run, never saved.
- `--settings PATH`, `--no-settings`.
- `--preview DIR`: renders the home, keyboard, selection, confirmation, busy,
  help, settings, dropdown, confirmation modal and startup screens to
  `NN-<screen>.ppm` and `.png` without opening SDL and without touching state;
  honors `--theme` and `--lang`.
- `--lang` accepts the six tags.

## 14. Testing

- New suites: `tests/test_settings.py`, `tests/test_settings_controller.py`,
  `tests/test_theme.py`, `tests/test_power.py`, `tests/test_diagnostics.py`,
  `tests/test_format.py`, `tests/test_font.py`, `tests/test_preview.py`.
- Updated suites: `test_i18n.py`, `test_config.py`, `test_commands.py`,
  `test_sdl_ui.py`, `test_ui.py`, `test_keyboard.py`, `test_state.py`,
  `test_download.py`, `test_policy.py`, `test_docs.py`, `test_install.py`.
- Layout budgets: every settings label, value and hint is measured in the six
  languages; the home action label is asserted to fit 123 px.
- `tests/test_policy.py`: every `i18n/*.json` catalog is allowed to hold non-English
  text; `tools/gen_font.py` may import `PIL`.
- The full suite runs on Python 3.10, 3.12 and 3.14.

## 15. Documentation

`README.md` gains the settings menu, themes, languages, chips, idle exit,
diagnostics, resume, the `settings.json` precedence and the new flags; the flags
table, the quick-command table (still eight commands) and the device checklist
stay consistent with the tests. `plan.md` and `docs/plan.md` are not touched, so
they stay byte-identical; `PROMPT.md` keeps its twenty sections.

## 16. Risks

- Translations are machine first drafts; register and terminology need a native
  speaker, German and French first.
- The console is at 97 % disk usage; every new file write must stay small.
- The gamepad mapping on the device is verified by the existing tests on a PC
  only; the input log variable added with the preview helps on the device.
- Resume changes documented behavior (`/exit` used to delete partials).

## Appendix A: new keys (English)

```
canvas.home.settings            Settings
settings.title                  Settings
settings.language               Language
settings.language_auto          Auto
settings.theme                  Theme
settings.max_results            Results per search
settings.region                 Preferred region
settings.predictor              Autocomplete
settings.dats                   DAT verification
settings.large_file_mb          Large file warning
settings.show_battery           Show battery
settings.show_clock             Show clock
settings.idle_timeout           Idle exit
settings.idle_never             Never
settings.idle_minutes           {minutes} min
settings.diagnostics            Run diagnostics
settings.export_report          Export report
settings.clear_history          Clear download history
settings.clear_lexicon          Clear learned words
settings.restore_defaults       Restore defaults
settings.on                     ON
settings.off                    OFF
settings.status_saved           Saved
settings.status_save_error      Could not save the settings.
settings.status_error           The action could not be completed.
settings.status_read_only      Read-only mode: changes are not saved.
settings.status_read_only_action This action is not available in read-only mode.
settings.confirm_title          Confirm
settings.confirm_clear_history  Clear the download history?
settings.confirm_clear_lexicon  Clear the learned words?
settings.confirm_restore        Restore the default settings?
settings.confirm_discard        Discard all partial downloads?
settings.confirm_cancel         Cancel
settings.confirm_ok             Confirm
settings.done_clear_history     Download history cleared.
settings.done_clear_lexicon     Learned words cleared.
settings.done_restore           Default settings restored.
settings.done_discard           Partial downloads discarded.
settings.done_report            Report saved: {file}
settings.error_report           Could not write the report.
settings.diagnostics_running    Running diagnostics...
hints.settings_move             Move
hints.settings_change           Change
hints.settings_select           Select
hints.settings_back             Back
hints.settings_page             Page
idle.warning                    Exiting in {seconds} s. Press any button to stay.
units.b                         B
units.kib                       KiB
units.mib                       MiB
units.gib                       GiB
units.tib                       TiB
units.mb                        MB
download.success_files.one      Saved {count} file to {path}.
download.success_files.other    Saved {count} files to {path}.
diagnostics.title               Diagnostics
diagnostics.status.ok           OK
diagnostics.status.warn         Warning
diagnostics.status.fail         Failed
diagnostics.check.python        Python version
diagnostics.check.state_dir     State directory
diagnostics.check.roms_root     ROMs directory
diagnostics.check.temp_dir      Temporary directory
diagnostics.check.space         Free space
diagnostics.check.network       Internet Archive
diagnostics.check.llm_host      Model API host
diagnostics.check.api_key       API key
diagnostics.check.tools         External tools
diagnostics.check.dicts         Frequency dictionaries
diagnostics.check.locale        Language
diagnostics.check.battery       Battery
diagnostics.check.partials      Partial downloads
diagnostics.check.settings      Settings file
diagnostics.check.theme         Theme contrast
diagnostics.detail.ok           OK
diagnostics.detail.missing      not found
diagnostics.detail.will_create  will be created at startup
diagnostics.detail.not_writable not writable
diagnostics.detail.reachable    reachable
diagnostics.detail.unreachable  unreachable
diagnostics.detail.present      present
diagnostics.detail.absent       absent
diagnostics.detail.from_env     from {source}
diagnostics.detail.from_file    from {source}
diagnostics.detail.missing_key  not configured
diagnostics.detail.free         {free} free of {total} ({percent})
diagnostics.detail.below_reserve {free} free; reserve is {reserve}
diagnostics.detail.partials     {count} partial files, {size}
diagnostics.detail.none         none
diagnostics.detail.language     {language} ({source})
diagnostics.detail.battery      {percent}% {status}
diagnostics.detail.battery_unknown not available
diagnostics.detail.settings_default defaults
diagnostics.detail.settings_file settings file
diagnostics.detail.contrast     {passed} of {total} pairs pass
diagnostics.cancelled           Diagnostics cancelled.
resume.available                A partial download exists ({percent}). It will be resumed.
resume.discard                  Discard partial downloads
history.action_redownload       Download again
history.action_delete           Delete from history
history.action_cancel           Cancel
history.confirm_delete          Delete this entry from the history?
history.done_delete             Entry deleted.
history.error_redownload        This entry cannot be downloaded again.
```

## Appendix B: keys whose text changes

The templates below stop carrying English words and units; the caller passes
localized, preformatted values.

- `space.summary`, `space.insufficient`, `download.insufficient_space`: byte
  counts become `{free}`, `{required}`, `{reserve}`, `{missing}` sizes.
- `warnings.large_file`: `{size}` and `{limit}` are localized sizes in MB.
- `warnings.disk_usage`: `{percent}` is a localized percentage; the word
  "percent" is removed.
- `progress.percent`, `canvas.disk`: `{percent}` is a localized percentage.
- `progress.download`: `{downloaded}`, `{total}`, `{speed}`, `{eta}` are
  localized; `progress.speed` and `progress.eta_seconds` take a preformatted
  value.
- `history.entry`: `{date}` is a localized date and time.
- `language.current`, `language.changed`, `language.auto`, the `/lang` usage
  text: no language names are hardcoded.
- `help.body`: mentions the six languages.

## Appendix C: rules for translators

1. Named placeholders only; the placeholder set of a key equals the English one.
2. One message is one sentence; never concatenate fragments.
3. No English words, units or number patterns inside a template.
4. Apostrophe U+2019 in French, Italian and Portuguese text; German quotes
   `„…“`; Portuguese quotes `“…”`; French `« … »` with U+00A0 inside and U+00A0
   before `; : ! ?`; no U+202F, U+2007, U+2009, U+2011, U+2060 or U+00AD.
5. Values are NFC.
6. Register as in section 3; prefer impersonal or imperative phrasing.
7. Labels stay within the width budget of their panel; when a translation is too
   long, shorten the leading words and keep the last word intact.
8. `settings.on` and `settings.off` are short uppercase words; `canvas.home.settings`
   is at most 12 characters.
9. Do not translate: `ROM`, `DAT`, `API`, `URL`, `BIOS`, theme names, language
   names, region names, keycap labels, file extensions.
