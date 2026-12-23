# M3: Header chips, idle exit, diagnostics and maintenance — Implementation Plan

Status: implemented (2026-12-22); device verification of the new chips, idle
exit and diagnostics checks remains pending.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Complete the settings menu and console ergonomics of M3: battery and clock chips in the header, idle auto-exit with a visible warning, a redacted diagnostics panel and report export, maintenance actions (clear history, clear learned words, discard partial downloads) and the optional SDL input log.

**Architecture:** `core/power.py` reads `/sys/class/power_supply`; `core/diagnostics.py` reuses the preflight checks and writes the redacted report; `core/state.py` gains clear/delete methods; `tools/download.py` gains a discard helper; `core/settings_controller.py` offers the new rows/actions; `ui/sdl_ui.py` and `ui/sdl_views.py` draw chips, the idle banner and the diagnostics panel; `core/app.py` wires the tick callback (battery every 30 s, clock per minute), the diagnostics/report jobs and the input log path.

**Tech Stack:** Python >= 3.10, standard library only for app code (`rich` for the terminal UI), SDL2 through `ctypes`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-22-settings-themes-i18n-design.md` (sections 3, 3.1 items 4, 8, 9, 10, 12; 4.3; 5; 8; 9; 10; 14; 15; Appendix A).

## Global Constraints

- English only in `.py` files and docs, except every `i18n/<tag>.json` catalog. No emojis anywhere.
- Python 3.10 floor: no `match`, no runtime `X | Y` outside `from __future__ import annotations`.
- App code imports the standard library, `rich` and local modules only; `scripts/` imports the standard library only; `tools/gen_font.py` may import `PIL`.
- `config.yaml` is never written by the app; `--dry-run` writes nothing; no unbounded caches.
- Tasks of one wave run in parallel in a single worktree. Touch only the files of your task, never run `git`. The orchestrator runs the whole suite and commits after each wave.
- Existing contract tests (`tests/test_policy.py`, `tests/test_docs.py`, `tests/test_i18n.py`, `tests/test_check_i18n.py`) must stay green at every wave end.

## Review Focus

- On a console without `/sys/class/power_supply` or with a malformed entry the battery chip is simply hidden and nothing raises.
- A clock or battery change must not break `test_idle_prompt_does_not_redraw_without_input`: no redraw without input while chips are off, and at most one redraw when the clock text changes.
- Idle exit never fires while busy or during the startup splash; any input resets it; the warning shows for the last 20 s and a redraw happens only when the shown second changes.
- The diagnostics job and the report export run off the UI thread with a cancel path; a cancelled or failed job leaves the UI usable and shows a status.
- The report never contains the API key or any secret; every config value shown is redacted by allowlist; the file stays under 256 KiB.

---

## Wave 1 (parallel)

### Task 1: Battery reader

**Files:**
- Create: `core/power.py`, `tests/test_power.py`

**Interfaces:**
- Produces `BatteryStatus(capacity: int, charging: bool, status: str)` (frozen dataclass) and `read_battery(root: str | os.PathLike[str] = "/sys/class/power_supply") -> BatteryStatus | None`. Reads `type`, `capacity`, `status` of every entry in sorted order; returns the first entry with `type == "Battery"` (case-insensitive) and a valid 0..100 integer capacity; `charging` is True for `charging`/`full`; returns `None` for any missing/unreadable/invalid tree, never raises.

- [ ] **Step 1: Write the failing tests** in `tests/test_power.py`: valid battery selected among a USB entry; charging and full statuses; missing root, file entries, unreadable capacity, non-integer capacity, out-of-range clamped/rejected, malformed status -> not charging, NUL root path -> None, no Battery type -> None.
- [ ] **Step 2: Run and see them fail** (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `core/power.py`.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_power.py tests/test_policy.py`.

### Task 2: State store clear and delete methods

**Files:**
- Modify: `core/state.py`
- Test: `tests/test_state.py`

**Interfaces:**
- Produces `StateStore.clear_history() -> None`, `StateStore.delete_history_entry(index: int) -> bool` (index in newest-first display order; returns False for an out-of-range index), `StateStore.clear_lexicon() -> None`. All respect `read_only` (no-op), do not create directories on no-op, and write atomically `{"schema_version": 1, "items": []}` (same shape as the existing files; check the existing validators/loaders first so an empty file is valid). `delete_history_entry` must not touch the ROM files.

- [ ] **Step 1: Write failing tests** in `tests/test_state.py`: clear history removes all items and keeps the file valid; delete removes only the chosen entry; delete with an out-of-range index returns False and leaves the file; clear history/lexicon on a missing file is a no-op that does not create the directory; read-only refuses all three; clear lexicon leaves history intact and vice versa.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_state.py tests/test_policy.py`.

### Task 3: Discard partial downloads helper

**Files:**
- Modify: `tools/download.py`
- Test: `tests/test_download.py`

**Interfaces:**
- Produces `discard_partial_downloads(temp_dir: str | os.PathLike[str]) -> int`: removes every regular `*.part` and `*.meta` file directly inside `temp_dir`, returns the number of files removed, tolerates a missing directory (returns 0) and ignores subdirectories; never follows symlinks.

- [ ] **Step 1: Write the failing tests** in `tests/test_download.py` (new section at the end): removes `.part` and `.meta` files and counts them; leaves other files; missing directory returns 0; symlink or directory named `x.part` is left alone.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_download.py tests/test_policy.py`.

### Task 4: Preflight refactor and diagnostics module

**Files:**
- Modify: `core/preflight.py`
- Create: `core/diagnostics.py`, `tests/test_diagnostics.py`

**Interfaces:**
- `core.preflight` exposes `evaluate_checks(config: AppConfig, *, env=None, net_probe=None) -> list[CheckResult]` with the same checks `run_check` produces today (python, rich, config handled by caller, paths, space, api_key, https, tools, locale); `run_check` loads the config and calls it, keeping its exact output and exit codes.
- `core.diagnostics`:
  - `run_diagnostics(cfg, translator, *, env=None, net_probe=None, battery_reader=None, settings_path=None, settings_source="defaults", state_dir=None, temp_dir=None, cancel=None, now=None) -> list[tuple[str, str, str]]`: returns rows `(status, title, detail)` where status is `ok`/`warn`/`fail` and title/detail are localized with keys `diagnostics.check.*`, `diagnostics.status.*`, `diagnostics.detail.*`. Checks: python, state_dir, roms_root, temp_dir, space, network (archive.org), llm_host, api_key (source only, never the value), tools, dicts, locale, battery, partials, settings, theme contrast (computed with the WCAG formula over the six themes, `diagnostics.detail.contrast`). Cancels promptly when `cancel` is set (return the rows gathered so far or an empty list; define one behavior and test it).
  - `write_report(path, cfg, translator, rows, *, env=None, log_path=None, secrets=None, now=None) -> Path`: atomic write (temp in same dir, fsync, replace, dir fsync, like `core/settings.py`) capped at 256 KiB; includes app version, Python/platform, the effective configuration with `llm.api_key` shown as `***REDACTED***` (never the value), the check rows, the `battery` snapshot if any and the last 200 lines of `log_path` if it exists; any string in `secrets` is replaced wherever it appears.
  - Keep the module importing no SDL and no `rich`.

- [ ] **Step 1: Write failing tests** in `tests/test_diagnostics.py`: rows cover all checks with localized titles; a planted fake API key `sk-test-secret-value` never appears in the report text; report stays under 256 KiB and is written atomically; `cancel` set before start returns promptly; missing log file tolerated; theme contrast check reports passing pairs; `evaluate_checks` keeps `run_check` results identical for a fixed config/env/probe.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement `evaluate_checks`, `core/diagnostics.py`.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_diagnostics.py tests/test_cli.py tests/test_policy.py`.

### Task 5: Catalog keys for M3 (English and Spanish)

**Files:**
- Modify: `i18n/en.json`, `i18n/es.json`
- Test: `tests/test_i18n_catalog.py`

**Interfaces:** add every key below to both catalogs with identical placeholders and nested shape. Keep the existing keys (`settings.confirm_restore`, `settings.done_restore`, `settings.status_*`).

| Key | English | Spanish |
|---|---|---|
| `settings.show_battery` | Show battery | Mostrar batería |
| `settings.show_clock` | Show clock | Mostrar reloj |
| `settings.idle_timeout` | Idle exit | Salida por inactividad |
| `settings.idle_never` | Never | Nunca |
| `settings.idle_minutes` | {minutes} min | {minutes} min |
| `settings.diagnostics` | Run diagnostics | Ejecutar diagnóstico |
| `settings.export_report` | Export report | Exportar informe |
| `settings.clear_history` | Clear download history | Borrar historial de descargas |
| `settings.clear_lexicon` | Clear learned words | Borrar palabras aprendidas |
| `settings.discard_partials` | Discard partial downloads | Descartar descargas parciales |
| `settings.confirm_clear_history` | Clear the download history? | ¿Borrar el historial de descargas? |
| `settings.confirm_clear_lexicon` | Clear the learned words? | ¿Borrar las palabras aprendidas? |
| `settings.confirm_discard` | Discard all partial downloads? | ¿Descartar todas las descargas parciales? |
| `settings.done_clear_history` | Download history cleared. | Se borró el historial de descargas. |
| `settings.done_clear_lexicon` | Learned words cleared. | Se borraron las palabras aprendidas. |
| `settings.done_discard` | Partial downloads discarded. | Se descartaron las descargas parciales. |
| `settings.done_report` | Report saved: {file} | Informe guardado: {file} |
| `settings.error_report` | Could not write the report. | No se pudo escribir el informe. |
| `settings.diagnostics_running` | Running diagnostics... | Ejecutando diagnóstico... |
| `idle.warning` | Exiting in {seconds} s. Press any button to stay. | Saliendo en {seconds} s. Presioná cualquier botón para quedarte. |
| `diagnostics.title` | Diagnostics | Diagnóstico |
| `diagnostics.status.ok` | OK | OK |
| `diagnostics.status.warn` | Warning | Aviso |
| `diagnostics.status.fail` | Failed | Error |
| `diagnostics.check.python` | Python version | Versión de Python |
| `diagnostics.check.state_dir` | State directory | Directorio de estado |
| `diagnostics.check.roms_root` | ROMs directory | Directorio de ROMs |
| `diagnostics.check.temp_dir` | Temporary directory | Directorio temporal |
| `diagnostics.check.space` | Free space | Espacio libre |
| `diagnostics.check.network` | Internet Archive | Internet Archive |
| `diagnostics.check.llm_host` | Model API host | Host de la API del modelo |
| `diagnostics.check.api_key` | API key | Clave de API |
| `diagnostics.check.tools` | External tools | Herramientas externas |
| `diagnostics.check.dicts` | Frequency dictionaries | Diccionarios de frecuencia |
| `diagnostics.check.locale` | Language | Idioma |
| `diagnostics.check.battery` | Battery | Batería |
| `diagnostics.check.partials` | Partial downloads | Descargas parciales |
| `diagnostics.check.settings` | Settings file | Archivo de ajustes |
| `diagnostics.check.theme` | Theme contrast | Contraste del tema |
| `diagnostics.detail.ok` | OK | OK |
| `diagnostics.detail.missing` | not found | no encontrado |
| `diagnostics.detail.will_create` | will be created at startup | se creará al iniciar |
| `diagnostics.detail.not_writable` | not writable | sin permiso de escritura |
| `diagnostics.detail.reachable` | reachable | accesible |
| `diagnostics.detail.unreachable` | unreachable | inaccesible |
| `diagnostics.detail.present` | present | presente |
| `diagnostics.detail.absent` | absent | ausente |
| `diagnostics.detail.from_env` | from {source} | desde {source} |
| `diagnostics.detail.from_file` | from {source} | desde {source} |
| `diagnostics.detail.missing_key` | not configured | sin configurar |
| `diagnostics.detail.free` | {free} free of {total} ({percent}) | {free} libres de {total} ({percent}) |
| `diagnostics.detail.below_reserve` | {free} free; reserve is {reserve} | {free} libres; la reserva es {reserve} |
| `diagnostics.detail.partials` | {count} partial files, {size} | {count} archivos parciales, {size} |
| `diagnostics.detail.none` | none | ninguno |
| `diagnostics.detail.language` | {language} ({source}) | {language} ({source}) |
| `diagnostics.detail.battery` | {percent}% {status} | {percent}% {status} |
| `diagnostics.detail.battery_unknown` | not available | no disponible |
| `diagnostics.detail.settings_default` | defaults | valores por defecto |
| `diagnostics.detail.settings_file` | settings file | archivo de ajustes |
| `diagnostics.detail.contrast` | {passed} of {total} pairs pass | {passed} de {total} pares correctos |
| `diagnostics.cancelled` | Diagnostics cancelled. | Diagnóstico cancelado. |

- [ ] **Step 1: Add the keys** to both catalogs and write failing tests in `tests/test_i18n_catalog.py`: the M3 keys exist in both catalogs with matching placeholders; `settings.*` row labels fit 300 px in `normal` and `hints.settings_*` stay under their budget (already tested in `tests/test_i18n.py`); `idle.warning` has `{seconds}`; no English text in the Spanish values where prose is expected (spot checks on `settings.show_battery`, `idle.warning`, `diagnostics.title`).
- [ ] **Step 2: Verify** `python3 -m pytest -q tests/test_i18n_catalog.py tests/test_policy.py` (the six-catalog tests in `tests/test_i18n.py` will fail until the four translations land in wave 2; report if you see it).

---

## Wave 2 (parallel, after wave 1)

### Task 6: Header chips, idle exit, diagnostics panel (SDL UI)

**Files:**
- Modify: `ui/sdl_views.py`, `ui/sdl_ui.py`
- Test: `tests/test_sdl_ui.py`

**Interfaces:**
- `SdlUI` new attributes and methods:
  - `show_battery: bool = False`, `show_clock: bool = False`, `battery: Any = None` (an object or mapping with `capacity` int and `charging` bool), `clock_text: str = ""`; `set_show_battery(enabled: bool)`, `set_show_clock(enabled: bool)`, `set_battery(status: Any)`, `set_clock_text(text: str)`.
  - `idle_timeout: float = 300.0`, `last_input_at: float | None = None` (lazy: first tick sets it to the current clock), `idle_remaining: int | None = None`; `set_idle_timeout(seconds: Any)`; `reset_idle(now=None)`; `_tick_idle(now)` called from `run_prompt` and `_run_modal_loop` on every iteration: skips when `busy`, `startup_stage` is set or `idle_timeout <= 0`; resets `last_input_at` when busy ends; when `idle_timeout - elapsed <= 20` sets `idle_remaining = ceil(remaining)` (redraw only when the integer changes) and at `<= 0` calls `_request_quit()`; any action or key resets `last_input_at` and clears `idle_remaining`.
  - `set_tick_callback(callback: Callable[[float], None] | None)` called with `now` after `_tick_idle(now)` in both loops.
  - `show_diagnostics(rows)`: opens the info panel with title `diagnostics.title` and rows `(style, f"{title} — {status}: {detail}")` — map status `ok`/`warn`/`fail` to info styles `ok`/`warn`/`fail` (add `"fail": ("small", "red")` to `_INFO_STYLES` in `ui/sdl_views.py`); sanitize untrusted text.
  - `_set_settings_status(key, kind, **params)` stores `settings_status_key`, `settings_status_kind`, `settings_status_params` (keep the old attribute name `settings_status` as the key for existing tests); `draw_settings` resolves `translator.t(status_key, **params)`.
  - `_settings_perform(action)`: for `diagnostics`, if the controller exposes a callable `diagnostics_runner`, run it on a daemon thread with a `threading.Event` cancel token inside a modal busy loop (use `set_busy("settings.diagnostics_running", None, cancel.set)`, poll `_poll_backend(POLL_TIMEOUT_MS)`, any of `east/south/select/start/ctrl_c` calls `_request_cancel()`, render animation ticks, `clear_busy()` at the end), then `show_diagnostics(rows)` or the `diagnostics.cancelled` status; for `export_report`, if the controller exposes a callable `report_writer`, run it the same way and set `settings.done_report` with `file=<basename>` or `settings.error_report`. For `clear_history`, `clear_lexicon`, `discard_partials`, `restore_defaults` and when the callables are absent, call `controller.perform(action)` as today, then show `controller.last_action_key` with `controller.last_action_params` when set, else the existing `_ACTION_DONE_KEYS` mapping.
- `ui/sdl_views.py draw_header` gains two optional keyword arguments `clock_text: str = ""`, `battery: Any = None` (read from `getattr(ui, "clock_text", "")` / `getattr(ui, "battery", None)` plus `show_clock`/`show_battery` in `render_ui`): chips are placed right to left after the language and disk chips: clock (`HH:mm` text in `small`, `theme.muted`, chip pad 7, height 22) and battery (14x8 outline, 2x4 nub, proportional fill, `{capacity}%` in `small`, colour `theme.lime` charging, `theme.red` <= 15, `theme.amber` <= 30, else `theme.text`, chip pad 7, height 22, with 4 px gap between icon and text). A chip is drawn only if its left edge is at least 8 px right of the tagline's right edge (`x_brand + text_width(tagline, "small") + 8`).
- `render_ui` draws the idle warning banner when `getattr(ui, "idle_remaining", None)` is a positive int: a centered chamfer strip above the footer (e.g. panel fill `theme.panel_deep`, border `theme.amber`) with `translator.t("idle.warning", seconds=remaining)` in the `normal` font, never covering the focused row or the footer hints.

- [ ] **Step 1: Write failing tests** in `tests/test_sdl_ui.py` (names): `test_header_draws_clock_and_battery_chips_only_when_enabled`, `test_header_battery_colors_by_capacity_and_charging`, `test_header_chips_skip_when_tagline_collides`, `test_home_does_not_redraw_when_chips_are_off`, `test_clock_text_change_marks_frame_dirty_once`, `test_idle_warning_appears_in_last_twenty_seconds`, `test_idle_exit_quits_after_timeout_and_any_input_resets`, `test_idle_paused_while_busy_and_during_startup`, `test_settings_status_resolves_params`, `test_settings_diagnostics_runs_runner_with_cancel`, `test_show_diagnostics_opens_info_panel_with_status_styles`.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_sdl_ui.py tests/test_settings_view.py tests/test_theme.py tests/test_policy.py`.

### Task 7: Settings controller rows, actions and jobs

**Files:**
- Modify: `core/settings_controller.py`
- Test: `tests/test_settings_controller.py`

**Interfaces:**
- `_VALUE_ROWS` extends with `show_battery`, `show_clock`, `idle_timeout`; `_ROW_KINDS` adds `show_battery: toggle`, `show_clock: toggle`, `idle_timeout: choice`; `_ACTIONS` becomes `("diagnostics", "export_report", "clear_history", "clear_lexicon", "discard_partials", "restore_defaults")`.
- Constructor: the existing `state_store` and `diagnostics_runner` keywords are used; add `report_writer: Callable[[threading.Event], Path] | None = None` and `temp_dir: Path | None = None` (default `cfg.paths.effective_temp_dir`). Expose read-only properties `diagnostics_runner` and `report_writer`.
- `get`: `show_battery` = `settings.show_battery if not None else False`; `show_clock` likewise; `idle_timeout` = `settings.idle_timeout if not None else DEFAULT_IDLE_TIMEOUT`.
- `choices`: toggles `settings.on`/`settings.off`; `idle_timeout` choices `[(value, idle_label(value))]` for `IDLE_TIMEOUTS` where 0 -> `settings.idle_never`, otherwise `translator.t("settings.idle_minutes", minutes=value // 60)`; `_validate` accepts only members of `IDLE_TIMEOUTS` (rejecting bools/others).
- `_apply_effect`: `show_battery` -> `ui.set_show_battery(value)`; `show_clock` -> `ui.set_show_clock(value)`; `idle_timeout` -> `ui.set_idle_timeout(value)` (use `getattr` guards so fake UIs without these methods still work). `apply_initial()` new method: applies theme, show_battery, show_clock, idle_timeout to the UI (uses the same `getattr` guards), so the app can replace its `ui.set_theme(controller.get("theme"))` call.
- `perform`:
  - `restore_defaults`: unchanged, plus applies the new effects (`show_battery`, `show_clock`, `idle_timeout`) through `_apply_effect` after clearing.
  - `clear_history`: `state_store.clear_history()`; `last_action_key = "settings.done_clear_history"`.
  - `clear_lexicon`: `state_store.clear_lexicon()`; `last_action_key = "settings.done_clear_lexicon"`.
  - `discard_partials`: `discard_partial_downloads(temp_dir)`; `last_action_key = "settings.done_discard"`.
  - `export_report`: when `report_writer` is callable call `report_writer(threading.Event())` -> path, `last_action_key = "settings.done_report"`, `last_action_params = {"file": path.name}`; otherwise call `core.diagnostics.run_diagnostics(...)` + `write_report(settings_path.parent / f"diagnostics-{stamp}.txt", ...)`; on `OSError`/errors set `last_action_key = "settings.error_report"`; never raise for an action outcome.
  - `diagnostics`: call `diagnostics_runner(threading.Event())` when callable (or `core.diagnostics.run_diagnostics` with `cfg` and translator), then call `ui.show_diagnostics(rows)` if the UI has it; `last_action_key = ""`; on error set `last_action_key = "settings.status_error"`.
  - Reset `last_action_key`/`last_action_params` at the start of every `perform`.
- In read-only mode all six actions raise `SettingsReadOnlyError` as today.

- [ ] **Step 1: Write failing tests** in `tests/test_settings_controller.py`: rows list the ten value rows plus the six actions; get/choices/validate for the new rows; `set` effects call the fake UI's `set_show_battery`/`set_show_clock`/`set_idle_timeout`; restore resets them; each action calls the right dependency (`state_store`, `discard_partial_downloads`, `report_writer`/`diagnostics_runner`) and sets `last_action_key`/`last_action_params`; read-only raises for every action; report export failure sets `settings.error_report`; `apply_initial` sets theme, chips and idle timeout.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_settings_controller.py tests/test_settings.py tests/test_policy.py`.

### Task 8: French catalog M3 keys (`i18n/fr.json`)

**Files:** modify `i18n/fr.json` and `tests/test_locale_fr.py`.

**Interfaces:** add every M3 key of Task 5 (the list is now in `i18n/en.json`: `settings.show_battery/show_clock/idle_timeout/idle_never/idle_minutes/diagnostics/export_report/clear_history/clear_lexicon/discard_partials/confirm_clear_history/confirm_clear_lexicon/confirm_discard/done_clear_history/done_clear_lexicon/done_discard/done_report/error_report/diagnostics_running`, `idle.warning`, and the whole `diagnostics` object) to the French catalog with identical placeholders; follow French rules already used in that catalog (imperative or `vous`, `’`, `« … »`, U+00A0 before `; : ! ?` and `%`, `Mo`, `{size} Mo`, no U+202F, NFC, no emoji). Values must be real French translations (the validator rejects values identical to English unless allowlisted).

- [ ] Add the keys, run `python3 scripts/check_i18n.py --lang fr` until clean, add at least four spot checks to `tests/test_locale_fr.py` (`settings.show_battery`, `settings.idle_timeout`, `idle.warning`, `diagnostics.title`; use `\uXXXX` escapes for non-ASCII literals), run `python3 -m pytest -q tests/test_locale_fr.py tests/test_policy.py`.

### Task 9: German catalog M3 keys (`i18n/de.json`)

**Files:** modify `i18n/de.json` and `tests/test_locale_de.py`.

**Interfaces:** add the same M3 key list from `i18n/en.json` (see Task 8) to the German catalog with identical placeholders; follow German rules already used in that catalog (impersonal/infinitive, `„…“`, `AN`/`AUS`, `MB`, `{size} MB`, no U+202F, NFC, no emoji). Values must be real German translations (the validator rejects values identical to English unless allowlisted).

- [ ] Add the keys, run `python3 scripts/check_i18n.py --lang de` until clean, add at least four spot checks to `tests/test_locale_de.py` (`settings.show_battery`, `settings.idle_timeout`, `idle.warning`, `diagnostics.title`; `\uXXXX` escapes), run `python3 -m pytest -q tests/test_locale_de.py tests/test_policy.py`.

### Task 10: Italian catalog M3 keys (`i18n/it.json`)

**Files:** modify `i18n/it.json` and `tests/test_locale_it.py`.

**Interfaces:** add the same M3 key list from `i18n/en.json` (see Task 8) to the Italian catalog with identical placeholders; follow Italian rules already used in that catalog (`tu`/infinitive, `’`, `«…»`, `SÌ`/`NO`, `MB`, `{size} MB`, no U+202F, NFC, no emoji). Values must be real Italian translations (the validator rejects values identical to English unless allowlisted).

- [ ] Add the keys, run `python3 scripts/check_i18n.py --lang it` until clean, add at least four spot checks to `tests/test_locale_it.py`, run `python3 -m pytest -q tests/test_locale_it.py tests/test_policy.py`.

### Task 11: Brazilian Portuguese catalog M3 keys (`i18n/pt-BR.json`)

**Files:** modify `i18n/pt-BR.json` and `tests/test_locale_pt_br.py`.

**Interfaces:** add the same M3 key list from `i18n/en.json` (see Task 8) to the Brazilian Portuguese catalog with identical placeholders; follow pt-BR rules already used in that catalog (`você`, `“…”`, `SIM`/`NÃO`, `MB`, `{size} MB`, no U+202F, NFC, no emoji). Values must be real Portuguese translations (the validator rejects values identical to English unless allowlisted).

- [ ] Add the keys, run `python3 scripts/check_i18n.py --lang pt-BR` until clean, add at least four spot checks to `tests/test_locale_pt_br.py`, run `python3 -m pytest -q tests/test_locale_pt_br.py tests/test_policy.py`.

---

## Wave 3 (parallel, after wave 2)

### Task 12: App wiring (sampling, jobs, initial effects)

**Files:**
- Modify: `core/app.py`
- Test: create `tests/test_m3_app.py`

**Interfaces:**
- `run_app` constructor for `SettingsController` passes `state_store=state_store`, `diagnostics_runner=...`, `report_writer=...`, `temp_dir=cfg.paths.effective_temp_dir`; `diagnostics_runner(cancel)` calls `core.diagnostics.run_diagnostics(cfg_ref["cfg"], translator, env=os.environ, net_probe=_dep(deps, "net_probe", None), battery_reader=battery_reader, settings_path=settings_bundle.path, settings_source="file" if settings file exists else "defaults", state_dir=cfg_ref["cfg"].paths.state_dir, temp_dir=cfg_ref["cfg"].paths.effective_temp_dir, cancel=cancel)`; `report_writer(cancel)` runs the same rows and `core.diagnostics.write_report(settings_bundle.path.parent / diagnostics-<UTC>.txt, cfg_ref["cfg"], translator, rows, env=os.environ, log_path=cfg_ref["cfg"].paths.log_file, secrets=[res.key.reveal()] if key else [])`.
- Injectable deps: `battery_reader` (default `core.power.read_battery`), `wall_clock` (default `datetime.now`).
- After the controller exists with a bundle: call `controller.apply_initial()` when available (replacing the direct `ui.set_theme` call); install the UI tick callback (`ui.set_tick_callback(...)` when the UI has it): every tick, if `ui.show_battery` and 30 s elapsed since the last read, call `battery_reader()` and `ui.set_battery(status)`; if `ui.show_clock`, compute `format_time(wall_clock(), translator.language)` and call `ui.set_clock_text(text)` only when it changed. Initial battery read happens on the first tick.
- Without a settings bundle (terminal UI, injected UIs), behaviour is unchanged.
- Cancel and quit paths keep working; the controller's diagnostics/report jobs never write state in `--dry-run` (`read_only` actions raise, no file written).
- Input log destination: when `ui.input_log` exists and `enabled()` is true, call `ui.input_log.configure(target)` where target is `<state_dir>/input.log` when the state directory exists and the run is not a dry run, and `None` (stderr) otherwise. Import it lazily so the app starts even before Task 13 lands.

- [ ] **Step 1: Write failing tests** in `tests/test_m3_app.py` with scripted SDL backend actions and fake `battery_reader`/`wall_clock`: enabling battery and clock rows updates the header state on ticks; battery read throttled to 30 s; clock text updates when the minute changes; diagnostics row opens the panel with rows from the injected runner; export report writes a file under the state dir; `--dry-run` leaves no file.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_m3_app.py tests/test_cli.py tests/test_dry_run_flow.py tests/test_policy.py`.

### Task 13: SDL input log

**Files:**
- Create: `ui/input_log.py`, `tests/test_input_log.py`
- Modify: `ui/sdl.py`, `ui/sdl_ui.py`

**Interfaces:**
- `ui.input_log`: `ENV_VAR = "KNULLI_ROM_AGENT_INPUT_LOG"`; `enabled(env=None) -> bool` (truthy values `1`, `true`, `yes`, `on`); `configure(path: str | os.PathLike[str] | None) -> None` (target file; `None` means stderr); `log(line: str) -> None` appends one sanitized line (no control characters, capped 200 chars, single line) when enabled; otherwise no-op. Never creates the state directory; opens in append mode with `encoding="utf-8"` and tolerates write errors.
- `ui/sdl.py` (raw backend polling) logs one line per raw SDL event with the event type and resolved action name; `SdlUI.handle_action` logs `action=<name>` where any `char:*` action is logged as `action=char`. Characters are never written.
- Task 12 calls `ui.input_log.configure(...)` from the app (`<state_dir>/input.log` when the state directory exists and the run is not a dry run, `None` for stderr otherwise), importing the module lazily.

- [ ] **Step 1: Write failing tests** in `tests/test_input_log.py`: disabled -> no file; enabled -> appends lines, strips control chars, caps length; `handle_action("char:x")` logs `char` not `x`; action names logged; configured path unavailable falls back silently.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `python3 -m pytest -q tests/test_input_log.py tests/test_sdl_ui.py tests/test_policy.py`.

### Task 14: Documentation for M3

**Files:**
- Modify: `README.md`, `tests/test_docs.py`

**Interfaces:**
- README: canvas controls rows for the settings menu (now up to fifteen rows plus the six actions; paging by L1/R1), header chips (clock and battery off by default, battery read every 30 s, colours), idle exit (values 0/1/5/10/30 min, default 5 min, warning in the last 20 s, never while busy or during startup), diagnostics panel and report export (redacted, `<state_dir>/diagnostics-<UTC>.txt`, 256 KiB cap), maintenance actions (clear history deletes records only, never ROM files; clear learned words; discard partial downloads), the `KNULLI_ROM_AGENT_INPUT_LOG` environment variable; update `## Status of this version`, `## Configuration` and the env var notes.
- `tests/test_docs.py`: extend the contract tokens/section test for the new README content (`KNULLI_ROM_AGENT_INPUT_LOG`, "idle", "battery", "diagnostics", `diagnostics-`).

- [ ] **Step 1: Write failing doc tests.**
- [ ] **Step 2: Update README until `python3 -m pytest -q tests/test_docs.py tests/test_policy.py` passes.**

---

## Integration (orchestrator)

- [ ] Run `python3 -m pytest -q` (M2 end: 1591 passed) and compare.
- [ ] Run `python3 scripts/check_i18n.py --require-all`.
- [ ] Render `python3 main.py --preview /tmp/opencode/m3-preview-<lang>` for two languages and look at the keyboard/settings/home images.
- [ ] Run `python3 main.py --check` and confirm exit code unchanged.
- [ ] Commit the wave.
