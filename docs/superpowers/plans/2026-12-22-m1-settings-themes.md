# M1: Settings menu, persistence and themes — Implementation Plan

Status: implemented (2026-12-22).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A gamepad-driven settings menu on the canvas home screen that changes language, theme, results per search, preferred region, autocomplete, DAT verification and the large-file warning, persists the changes in `settings.json`, offers six color themes, and renders its screens to image files so they can be checked without a console.

**Architecture:** `core/settings.py` holds the vocabulary and the store; `ui/theme.py` holds six palettes behind `get_theme`; `core/settings_controller.py` applies and persists each change; `ui/settings_view.py` draws the screen and `SdlUI` owns its state; `main.py` resolves defaults < `config.yaml` < `settings.json` < CLI and hands a bundle to `run_app`.

**Tech Stack:** Python >= 3.10, standard library only for app code (`rich` for the terminal UI), SDL2 through `ctypes`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-22-settings-themes-i18n-design.md` (sections 3, 3.1, 4, 5, 6, 13, 14, 15 and Appendix A).

## Global Constraints

- English only in code, comments, identifiers, test names, log messages and docs, except `i18n/es.json` and the Spanish data files listed in `tests/test_policy.py`. No emojis anywhere.
- Python 3.10 floor: no `match`, no runtime `X | Y` outside `from __future__ import annotations`.
- App code imports the standard library, `rich` and local modules only; `scripts/` imports the standard library only.
- `config.yaml` is never written by the app.
- `--dry-run` writes nothing: no file, no directory, no quarantine.
- The console has 1 GB of RAM and `/userdata` at 97 % usage: no unbounded caches.
- Tasks of one wave run in parallel in a single worktree. Touch only the files of your task, never run `git`, and end with `python3 -m pytest -q <your test files> tests/test_policy.py` passing. The orchestrator runs the whole suite and commits after each wave.

## Review Focus

- A `settings.json` written by a newer version, or with unknown keys, must not stop the app: defaults plus a warning, file untouched (Task 1).
- A `settings.json` truncated by a power cut must not stop the app: quarantine and defaults (Task 1).
- A failed save (unwritable directory, full disk) must leave the previous file intact, keep the value in memory and show the error (Tasks 1, 3, 4).
- A flag override (`--lang`, `--no-predictor`, `--theme`) and a menu change in the same session must follow spec section 3.1 item 2 (Tasks 4, 5).
- Switching theme six times in a row must repaint every frame and must not grow the canvas blend cache (Task 3).

---

## Wave 1 (parallel)

### Task 1: Settings vocabulary, settings store, themes and configuration overrides

**Files:**
- Create: `core/settings.py`, `tests/test_settings.py`, `tests/test_theme.py`
- Modify: `ui/theme.py`, `core/config.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: `i18n.SUPPORTED_LANGUAGES` (the tags the app can display; `("en", "es")` in M1), `dataclasses.replace`.
- Produces, in `core.settings`: `LANGUAGES = ("en", "es", "fr", "de", "it", "pt-BR")`, `LANGUAGE_NAMES`, `THEME_NAMES = ("cyberpunk", "matrix", "amber_crt", "synthwave", "game_boy", "knulli")`, `DEFAULT_THEME = "cyberpunk"`, `IDLE_TIMEOUTS = (0, 60, 300, 600, 1800)`, `DEFAULT_IDLE_TIMEOUT = 300`, `LARGE_FILE_CHOICES = (128, 256, 512, 1024, 2048, 4096, 8192)`, `MAX_RESULTS_RANGE = (1, 8)`, `SETTINGS_SCHEMA_VERSION = 1`, `SETTINGS_FILENAME = "settings.json"`, `SETTINGS_ENV_VAR = "KNULLI_ROM_AGENT_SETTINGS"`, `Settings`, `SettingsError`, `SettingsReadOnlyError(SettingsError)`, `SettingsBundle(file_cfg, overrides, settings, path, read_only, theme_override)`, `default_settings_path(state_dir) -> Path`, `load_settings(path) -> tuple[Settings, list[str]]`, `save_settings(path, settings) -> None`, `clear_settings(path) -> None`, `apply_settings(cfg, settings)`.
- Produces, in `ui.theme`: `THEMES: dict[str, Theme]`, `THEME_LABELS`, `get_theme(name) -> Theme`, and the existing `THEME` alias.
- Produces, in `core.config`: `apply_overrides(cfg, overrides) -> AppConfig`.
- `apply_settings` maps `language`, `max_results`, `preferred_region`, `predictor`, `dats_enabled` and `large_file_mb` onto `AppConfig`. `theme`, `show_battery`, `show_clock` and `idle_timeout` have no configuration field and are left to the controller.

- [ ] **Step 1: Record the reference frame hash**

Before editing anything, build `Canvas(640, 480)`, a stub UI with `translator = Translator("en")` and the attributes that `render_ui`, `draw_home` and `draw_hints` read (`home_focus`, `buffer`, `transcript`, `transcript_scroll`, `search_all_systems`, `selected_system`, `busy`, `confirm_active`, `selection_active`, `system_dropdown_open`, `keyboard_open`, `info_panel`, `startup_stage`, `disk_usage_percent`, `clock`), call `render_ui(canvas, ui, now=0.0)` and print `hashlib.sha256(bytes(canvas.buffer)).hexdigest()`. This value becomes `DEFAULT_HOME_FRAME_SHA256` in `tests/test_theme.py`.

- [ ] **Step 2: Write the failing store tests** in `tests/test_settings.py`

- `test_load_missing_file_returns_defaults_without_creating_anything`
- `test_save_and_load_round_trip_writes_only_set_keys`: the file has `"version": 1`, sorted keys, two-space indent, trailing newline, and no key whose value is `None`.
- `test_unknown_key_and_wrong_type_fall_back_per_field_with_warning`: `{"theme": 5, "max_results": "8", "predictor": "yes"}` keeps the other fields and returns one warning per bad field.
- `test_unknown_language_and_theme_fall_back_with_warning`: language is checked against `i18n.SUPPORTED_LANGUAGES`, theme against `THEME_NAMES`.
- `test_newer_version_yields_defaults_and_leaves_file_untouched` (Review Focus)
- `test_corrupt_file_is_quarantined_and_defaults_are_used`: the quarantined name matches `settings.json.corrupt-*` (Review Focus)
- `test_load_does_not_create_the_directory`
- `test_save_is_atomic_and_leaves_no_temporary_file`: with `os.replace` patched to raise `OSError`, `save_settings` raises `SettingsError`, the previous file content is unchanged and no temporary file remains (Review Focus)
- `test_save_all_none_removes_the_file`
- `test_apply_settings_replaces_fields_and_puts_region_first`: `preferred_region="Japan"` on a config with `("USA", "World", "Europe")` yields `("Japan", "USA", "World", "Europe")`
- `test_default_settings_path_uses_state_dir`

- [ ] **Step 3: Run the store tests and see them fail**

Run: `python3 -m pytest -q tests/test_settings.py`
Expected: collection error, `core.settings` not found.

- [ ] **Step 4: Implement `core/settings.py`** as specified in design sections 4.1 and 3.1 item 2. Validation of `preferred_region` is limited to a non-empty string of at most 32 characters without control characters. `load_settings` never raises and never creates anything; in a read-only store it does not quarantine either (add a `read_only: bool = False` parameter).

- [ ] **Step 5: Write the failing theme tests** in `tests/test_theme.py`

- `test_six_themes_are_complete_distinct_and_named`: `set(THEMES) == set(THEME_NAMES)`, every role present, pairwise distinct.
- `test_cyberpunk_keeps_the_previous_palette`: the explicit RGB values of today's `CYBERPUNK`.
- `test_default_home_frame_is_unchanged`: the hash from Step 1.
- `test_every_theme_meets_contrast_thresholds`: WCAG relative luminance; text on bg at least 7:1, muted 4.5:1, faint 3:1, each of the seven accents 3:1 on bg and on `panel_deep`.
- `test_get_theme_falls_back_to_the_default`
- `test_theme_is_frozen`
- `test_derived_dim_colors_keep_their_ratios`

- [ ] **Step 6: Run the theme tests and see them fail**

Run: `python3 -m pytest -q tests/test_theme.py`
Expected: failures on `THEMES`, `get_theme`, `THEME_NAMES`.

- [ ] **Step 7: Implement `ui/theme.py`**

`Theme` gains `name: str = ""` as its last field. `THEMES` holds the six palettes with the RGB values copied verbatim from `/home/user/Projects/roms-dashboard/roms_dashboard/ui/theme.py`, without `bg_scan`. The derived `*_dim` ratios do not change. `THEME_LABELS` is untranslated. `get_theme` returns the default for an unknown name. `THEME` stays the cyberpunk palette.

- [ ] **Step 8: Write the failing override test** in `tests/test_config.py`

`test_apply_overrides_matches_load_config_with_overrides`: for a config file with non-default values and `ConfigOverrides(roms_root=..., state_dir=..., lang="es", color="never", no_predictor=True)`, `apply_overrides(load_config(path), overrides) == load_config(path, overrides=overrides)`.

- [ ] **Step 9: Run it and see it fail**

Run: `python3 -m pytest -q tests/test_config.py::test_apply_overrides_matches_load_config_with_overrides`
Expected: `AttributeError: module 'core.config' has no attribute 'apply_overrides'`.

- [ ] **Step 10: Implement `apply_overrides` in `core/config.py`**

Move the override application out of `_build_config` into `apply_overrides(cfg, overrides)`; `load_config` calls it when overrides are given, so its behavior and signature do not change.

- [ ] **Step 11: Verify**

Run: `python3 -m pytest -q tests/test_settings.py tests/test_theme.py tests/test_config.py tests/test_sdl_ui.py tests/test_policy.py`
Expected: all pass.

### Task 2: Catalog keys for the settings screen

**Files:**
- Modify: `i18n/en.json`, `i18n/es.json`
- Test: `tests/test_i18n.py`

**Interfaces:**
- Consumes: nothing from other tasks.
- Produces: the keys below, which Task 3 renders.

| Key | English | Spanish |
|---|---|---|
| `canvas.home.settings` | Settings | Ajustes |
| `settings.title` | Settings | Configuración |
| `settings.language` | Language | Idioma |
| `settings.language_auto` | Auto | Auto |
| `settings.theme` | Theme | Tema |
| `settings.max_results` | Results per search | Resultados por búsqueda |
| `settings.region` | Preferred region | Región preferida |
| `settings.predictor` | Autocomplete | Autocompletado |
| `settings.dats` | DAT verification | Verificación DAT |
| `settings.large_file_mb` | Large file warning | Aviso de archivo grande |
| `settings.large_file_value` | {size} MB | {size} MB |
| `settings.restore_defaults` | Restore defaults | Restaurar valores por defecto |
| `settings.on` | ON | SÍ |
| `settings.off` | OFF | NO |
| `settings.status_saved` | Saved | Guardado |
| `settings.status_save_error` | Could not save the settings. | No se pudieron guardar los ajustes. |
| `settings.status_error` | The action could not be completed. | No se pudo completar la acción. |
| `settings.status_read_only` | Read-only mode: changes are not saved. | Modo de solo lectura: los cambios no se guardan. |
| `settings.status_read_only_action` | This action is not available in read-only mode. | Esta acción no está disponible en modo de solo lectura. |
| `settings.confirm_title` | Confirm | Confirmar |
| `settings.confirm_restore` | Restore the default settings? | ¿Restaurar los valores por defecto? |
| `settings.confirm_cancel` | Cancel | Cancelar |
| `settings.confirm_ok` | Confirm | Confirmar |
| `settings.done_restore` | Default settings restored. | Se restauraron los valores por defecto. |
| `hints.settings_move` | Move | Mover |
| `hints.settings_change` | Change | Cambiar |
| `hints.settings_select` | Select | Elegir |
| `hints.settings_back` | Back | Volver |
| `hints.settings_page` | Page | Página |

- [ ] **Step 1: Write the failing tests** in `tests/test_i18n.py`

- `test_settings_screen_keys_exist_in_both_catalogs_with_matching_placeholders`
- `test_home_action_labels_fit_four_buttons`: `Canvas(640, 480).text_width(translator.t(key), "normal") <= 123` for `canvas.home.search`, `canvas.home.history`, `canvas.home.exit` and `canvas.home.settings` in `en` and `es`.

- [ ] **Step 2: Run and see them fail**

Run: `python3 -m pytest -q tests/test_i18n.py -k "settings_screen_keys or four_buttons"`
Expected: failures on missing keys.

- [ ] **Step 3: Add the keys** to both catalogs, keeping the existing order of sections and the Spanish voseo register.

- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_i18n.py tests/test_policy.py`
Expected: all pass.

---

## Wave 2 (parallel, after wave 1 is merged)

### Task 3: Canvas settings screen, theme runtime and preview

**Files:**
- Create: `ui/settings_view.py`, `ui/preview.py`, `tests/test_settings_view.py`, `tests/test_preview.py`
- Modify: `ui/sdl_ui.py`, `ui/sdl_views.py`, `ui/canvas.py`, `ui/input.py`, `tests/test_sdl_ui.py`

**Interfaces:**
- Consumes: `ui.theme.get_theme`, `ui.theme.DEFAULT_THEME` (Task 1); the catalog keys of Task 2; the controller protocol of design section 4.3 (`rows`, `get`, `choices`, `set`, `perform`) through a fake controller in tests.
- Produces:
  - `ui.settings_view`: `SETTINGS_PANEL = (14, 78, 612, 344)`, `SETTINGS_ROW_H = 36`, `SETTINGS_VISIBLE_ROWS = 8`, `draw_settings(canvas, theme, translator, ui)`, `draw_settings_dropdown(canvas, theme, translator, ui)`, `draw_settings_confirm(canvas, theme, translator, ui)`.
  - `SdlUI`: constructor keyword `settings_controller=None`; attributes `settings_controller`, `settings_open`, `settings_rows`, `settings_index`, `settings_scroll`, `settings_dropdown`, `settings_confirm`, `settings_status`, `settings_status_kind`, `theme_name`; methods `open_settings()`, `close_settings()`, `set_theme(name)`, `apply_language(value)`.
  - `Canvas.clear_text_blend_cache()`.
  - `ui.input.KEY_NAMES` gains `page_up` and `page_down`; `SdlUI.handle_key` maps them to `prev_view` and `next_view`.
  - `ui.preview.render_preview(directory, *, cfg, theme=None, lang=None, settings_path=None) -> list[str]`.
  - `apply_language(value)`: `auto` calls `translator.enable_auto()`, a tag calls `translator.set_language(tag)`; both update the predictor language, refresh the keyboard picker when it is open and mark the frame dirty.

- [ ] **Step 1: Write the failing screen tests** in `tests/test_settings_view.py` with a `FakeController` that records calls and returns fixed rows, values and choices

- `test_settings_screen_renders_every_row_and_marks_the_focused_row`
- `test_settings_left_right_change_choice_stepper_and_toggle`: a choice cycles with wrap, the stepper clamps at 1 and 8, a toggle flips; each change calls `controller.set(key, value)`.
- `test_settings_a_opens_dropdown_and_selects_the_highlighted_value`
- `test_settings_b_closes_the_dropdown_first_then_the_screen`
- `test_settings_action_row_opens_confirmation_with_cancel_focused`: the confirmation opens with index 0 (Cancel); `east` on Cancel closes it without calling `perform`.
- `test_settings_confirmation_confirm_calls_perform`
- `test_settings_page_keys_move_eight_rows`
- `test_settings_status_line_shows_a_save_error`: `controller.set` raising `SettingsError` puts `settings.status_save_error` on the status line with kind `error` (Review Focus)
- `test_settings_read_only_status_is_shown_once`
- `test_home_has_four_actions_with_a_controller_and_three_without`
- `test_settings_is_closed_by_quit_and_cannot_open_while_busy`
- `test_settings_screen_renders_in_every_theme_without_error`

- [ ] **Step 2: Run and see them fail**

Run: `python3 -m pytest -q tests/test_settings_view.py`
Expected: collection error, `ui.settings_view` not found.

- [ ] **Step 3: Implement `ui/settings_view.py` and the `SdlUI` state and handlers** as specified in design section 5. The home row uses `("search", "history", "exit")` plus `("settings", "canvas.home.settings")` when `settings_controller` is not `None`, with `action_w = (row_w - (n - 1) * gap) // n`; `_move_home_focus` and the row drawing share one `home_actions(ui)` helper. The screen is added to `render_ui`, `handle_action`, `modal_active`, `_request_quit`, `set_busy` and the guards of `open_keyboard`, `open_selection` and `_open_confirmation`. `core/app.py::_close_modals` is not touched in this task; Task 5 adds the settings screen there.

- [ ] **Step 4: Write the failing theme-runtime tests** in `tests/test_sdl_ui.py`

- `test_theme_switch_repaints_and_clears_caches`: after `set_theme`, the frame differs, `_frame_cache` and `_startup_cache` are `None`, and the canvas blend cache is empty (Review Focus)
- `test_six_themes_render_distinct_home_frames`
- `test_physical_keyboard_page_keys_map_to_prev_and_next_view`
- update `test_home_focus_navigation_and_minimal_actions_render` for the order search, history, exit, settings

- [ ] **Step 5: Run and see them fail**

Run: `python3 -m pytest -q tests/test_sdl_ui.py -k "theme or page_keys or home_focus"`
Expected: failures.

- [ ] **Step 6: Implement the theme runtime**: `render_ui` and `refresh_startup_animation` take the theme from `ui.theme_name`; `set_theme` validates through `get_theme`, clears both caches, calls `canvas.clear_text_blend_cache()` and marks the frame dirty; `Canvas.clear_text_blend_cache` empties `_text_blend_cache`; `ui/input.py` and `handle_key` gain the page keys.

- [ ] **Step 7: Write the failing preview tests** in `tests/test_preview.py`

- `test_render_preview_writes_ten_screens_as_ppm_and_png`: twenty files named `NN-<screen>.ppm` and `NN-<screen>.png`; each PNG starts with the PNG signature; each PPM starts with `P6\n640 480\n255\n`.
- `test_render_preview_honors_theme_and_lang`: the home image differs between two themes and between two languages.
- `test_render_preview_writes_no_state`: the directory holds only the twenty images.

- [ ] **Step 8: Run and see them fail**

Run: `python3 -m pytest -q tests/test_preview.py`
Expected: collection error, `ui.preview` not found.

- [ ] **Step 9: Implement `ui/preview.py`**

`render_preview` builds a headless `SdlUI` with a null backend (no SDL call), renders home, keyboard, selection, confirmation, busy, help, settings, settings dropdown, settings confirmation and startup, and writes each frame as binary P6 PPM and as PNG (signature, `IHDR` 640x480 depth 8 color type 2, `IDAT` with zlib over rows prefixed by filter byte 0, `IEND`, CRC32 on every chunk). It returns the written paths. It reads `settings_path` when given and never writes state.

- [ ] **Step 10: Verify**

Run: `python3 -m pytest -q tests/test_settings_view.py tests/test_preview.py tests/test_sdl_ui.py tests/test_policy.py`
Expected: all pass.

### Task 4: Settings controller

**Files:**
- Create: `core/settings_controller.py`, `tests/test_settings_controller.py`
- Modify: `tools/dats.py`, `tests/test_dats.py`

**Interfaces:**
- Consumes: `core.settings` (Task 1), `ui.theme` (Task 1), `i18n.Translator`, `data/keywords.json`, `tools.dats.DatStore`.
- Produces: `core.settings_controller.SettingsController` with the constructor and methods of design section 4.3, and `DatStore.set_enabled(enabled: bool) -> None` (sets the flag and drops the cached indexes).

- [ ] **Step 1: Write the failing controller tests** in `tests/test_settings_controller.py` with a fake UI that records `set_theme`, `set_predictor` and `apply_language`, a real `Translator("en")`, a real `Settings` store in `tmp_path`, and a base `AppConfig` with non-default values

- `test_rows_offer_the_seven_value_rows_and_restore_defaults`
- `test_get_returns_effective_values_from_the_configuration`
- `test_choices_cover_language_theme_results_region_and_large_file`: language is `auto` plus every tag of `SUPPORTED_LANGUAGES` with its endonym; theme uses `THEME_LABELS`; region lists `USA`, `World`, `Europe` first, then the other canonicals of `data/keywords.json` sorted; a non-canonical current region and a `large_file_mb` outside `LARGE_FILE_CHOICES` appear first in their lists.
- `test_set_applies_live_and_persists`: after `set("theme", "matrix")` the file holds `"theme": "matrix"`, the UI recorded `set_theme("matrix")` and the sink received a configuration with the new value.
- `test_set_language_auto_and_tag`: `auto` resolves from the environment; a tag calls `apply_language(tag)` and the predictor language follows.
- `test_set_max_results_region_and_large_file_replace_the_configuration`: region puts the chosen value first.
- `test_set_predictor_builds_through_the_factory_and_clears_on_off`
- `test_set_dats_calls_dat_store_set_enabled`
- `test_set_rejects_invalid_values`: `ValueError` for an unknown theme or language, `max_results` 0 or 9 or `True`, a non-boolean toggle, `large_file_mb` 0.
- `test_read_only_never_writes_and_refuses_restore_defaults`: `SettingsReadOnlyError` (Review Focus)
- `test_save_failure_keeps_the_value_in_memory_and_raises`: with `os.replace` failing, `set` raises `SettingsError`, the UI already recorded the change and the file is unchanged (Review Focus)
- `test_flag_override_shows_first_and_a_menu_change_wins_for_the_session`: with `--lang es` the row shows `es`; after `set("language", "fr")` the row shows `fr` and the file holds `fr`; `perform("restore_defaults")` brings `es` back (Review Focus)
- `test_restore_defaults_clears_the_file_and_reapplies_every_effect`

- [ ] **Step 2: Run and see them fail**

Run: `python3 -m pytest -q tests/test_settings_controller.py`
Expected: collection error, `core.settings_controller` not found.

- [ ] **Step 3: Implement `core/settings_controller.py`**

The effective configuration is `apply_overrides(apply_settings(file_cfg, settings), overrides_without_menu_wins)`, where `overrides_without_menu_wins` is `cli_overrides` with the fields the menu changed in this session cleared. The theme is `theme_override or settings.theme or DEFAULT_THEME` at start, and a menu change sets both the session value and `settings.theme`. `set` validates, updates `Settings`, recomputes the configuration, calls `cfg_sink`, applies the live effect, then saves unless read-only. The field map is `region -> preferred_region` and `dats -> dats_enabled`.

- [ ] **Step 4: Add `DatStore.set_enabled`** with a test in `tests/test_dats.py`: `test_set_enabled_clears_cached_indexes`.

- [ ] **Step 5: Verify**

Run: `python3 -m pytest -q tests/test_settings_controller.py tests/test_dats.py tests/test_policy.py`
Expected: all pass.

---

## Wave 3 (parallel, after wave 2 is merged)

### Task 5: Application wiring and command line

**Files:**
- Modify: `main.py`, `core/app.py`
- Test: `tests/test_cli.py`, `tests/test_sdl_ui.py`, `tests/test_dry_run_flow.py`

**Interfaces:**
- Consumes: `core.settings` (Task 1), `core.settings_controller.SettingsController` (Task 4), `SdlUI` settings and theme API (Task 3), `ui.preview.render_preview` (Task 3).
- Produces: `run_app(..., settings_bundle: SettingsBundle | None = None)`; the flags `--theme NAME`, `--settings PATH`, `--no-settings`, `--preview DIR`.

- [ ] **Step 1: Write the failing CLI tests** in `tests/test_cli.py` and `tests/test_dry_run_flow.py`

- `test_parser_accepts_theme_settings_and_preview_flags`
- `test_settings_path_precedence_flag_then_env_then_state_dir`
- `test_no_settings_neither_reads_nor_writes`
- `test_theme_flag_is_not_saved`: a run with `--theme matrix` leaves no `settings.json`; a later run without the flag starts with the default theme
- `test_dry_run_settings_menu_writes_nothing` in `tests/test_dry_run_flow.py`: a dry run that changes a row in the menu creates no file and no directory

- [ ] **Step 2: Write the failing end-to-end tests** in `tests/test_sdl_ui.py`

- `test_run_app_sdl_home_has_four_actions_with_a_settings_bundle`
- `test_run_app_sdl_settings_menu_changes_theme_and_persists`: open the menu from the home screen, change the theme, quit; a second run starts with that theme
- `test_run_app_sdl_without_bundle_keeps_three_actions`

- [ ] **Step 3: Run and see them fail**

Run: `python3 -m pytest -q tests/test_cli.py tests/test_sdl_ui.py -k "settings or theme or preview or four_actions"`
Expected: failures.

- [ ] **Step 4: Implement `main.py`**

Add the four flags. After the `--check` branch: load the file configuration with path overrides only, apply `_local_paths_for_pc`, resolve the settings path (`--settings`, then `KNULLI_ROM_AGENT_SETTINGS`, then `default_settings_path(cfg.paths.state_dir)`), load the settings unless `--no-settings`, compute `cfg = apply_overrides(apply_settings(file_cfg, settings), overrides)`, build the `SettingsBundle` with `read_only = dry_run or no_settings` and `theme_override`, and pass it to `run_app`. `--preview DIR` returns after `render_preview(...)` with code 0 and touches no state. `--check` is unchanged.

- [ ] **Step 5: Implement `core/app.py`**

`run_app` takes `settings_bundle`. Inside it, `cfg_ref = {"cfg": cfg}` and `predictor_ref = {"p": None}` replace the later reads of `cfg` and `predictor` in the loop and in the cleanup. `_set_cfg(new_cfg)` updates `cfg_ref`, `ctx.cfg`, `ui.cfg` and `command_ctx.cfg`. The predictor factory returns the existing predictor or builds one with the current settings. When a bundle is present, build the controller after the state store, the DAT store and the predictor exist, set `ui.settings_controller`, and call `ui.set_theme(controller.get("theme"))`. Add the settings screen to `_close_modals`. The `/lang` handler calls `ui.apply_language(target)` when the UI has it. The terminal UI gets `settings_controller = None`.

- [ ] **Step 6: Verify**

Run: `python3 -m pytest -q tests/test_cli.py tests/test_sdl_ui.py tests/test_dry_run_flow.py tests/test_policy.py`
Expected: all pass. `tests/test_docs.py` fails on the flags table until Task 6 lands; that is expected.

### Task 6: Documentation

**Files:**
- Modify: `README.md`, `tests/test_docs.py`

**Interfaces:**
- Consumes: the flag set of Task 5 (`--theme`, `--settings`, `--no-settings`, `--preview`) and the behavior of Tasks 1 to 5.
- Produces: a README that satisfies `tests/test_docs.py`.

- [ ] **Step 1: Write the failing documentation tests** in `tests/test_docs.py`

- extend `test_readme_covers_install_config_and_security_contracts` with `settings.json`, `--no-settings`, `--preview`, `KNULLI_ROM_AGENT_SETTINGS`, `cyberpunk`, `game_boy`
- `test_readme_settings_menu_section_documents_rows_controls_and_precedence`: the `## Settings menu` section names the four home actions, the eight rows of M1, the controls (D-pad, Left/Right, East (A), South (B), L1/R1), the precedence chain and the read-only modes

- [ ] **Step 2: Run and see them fail**

Run: `python3 -m pytest -q tests/test_docs.py`
Expected: failures.

- [ ] **Step 3: Update `README.md`**

Add `## Settings menu` (rows, controls, persistence, precedence, read-only modes, restore defaults) and `## Themes` (six names, live switch, default), the four flags in `## CLI flags (\`main.py\`)`, a `settings.json` subsection under `## Configuration`, the canvas controls table row for the settings action, a line in `## Status of this version`, and two numbered rows in `## Verify on device`. Keep the quick-command table at eight commands and every existing contract token.

- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_docs.py tests/test_policy.py`
Expected: all pass once Task 5 has landed.

---

## Integration (orchestrator)

- [ ] Run `python3 -m pytest -q` and compare the count with the baseline of 1418.
- [ ] Render `python3 main.py --preview /tmp/opencode/m1-preview` for each of the six themes and for `en` and `es`, and look at the settings, dropdown and confirmation images.
- [ ] Commit the wave.
