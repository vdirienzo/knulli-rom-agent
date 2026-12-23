# M2: French, German, Italian and Brazilian Portuguese — Implementation Plan

Status: implemented (2026-12-22).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship the interface in English, Spanish, French, German, Italian and Brazilian Portuguese: explicit persisted language, locale mapping, plural-aware and localized numbers, sizes, percentages and dates, the missing font glyphs, a pan-European accents layer, and a stdlib catalog validator.

**Architecture:** `i18n/__init__.py` owns the six tags, locale resolution, lazy catalogs, plural selection (`tn`) and drop of the automatic language switch; `i18n/format.py` owns the CLDR-derived tables; `i18n/languages.json` holds the endonyms; the six `i18n/*.json` catalogs stay the text source; `tools/gen_font.py` appends glyphs to `data/ui_font.bin`; `scripts/check_i18n.py` guards parity and glyph coverage.

**Tech Stack:** Python >= 3.10, standard library only for app code and scripts (Pillow only in `tools/gen_font.py` on the development machine), SDL2 via `ctypes`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-22-settings-themes-i18n-design.md` (sections 3, 3.1, 7, 14, 15, Appendix A, B and C).

## Global Constraints

- English only in code, comments, identifiers, test names, log messages and docs, except every `i18n/<tag>.json` catalog (non-English text) and the Spanish data files listed in `tests/test_policy.py`. No emojis anywhere.
- Python 3.10 floor: no `match`, no runtime `X | Y` outside `from __future__ import annotations`.
- App code imports the standard library, `rich` and local modules only; `scripts/` imports the standard library only; `tools/gen_font.py` may import `PIL`.
- `config.yaml` is never written by the app.
- `--dry-run` writes nothing.
- No unbounded caches: catalogs and translated strings load lazily, one language at a time.
- Tasks of one wave run in parallel in a single worktree. Touch only the files of your task, never run `git`; the orchestrator runs the whole suite and commits after each wave. Test files are owned by the task named as their owner; do not edit another task's test file.

## Review Focus

- A stored or configured language whose tag has a region (`fr_CA`, `pt_BR.UTF-8`, `de-AT`, `pt-PT`) resolves to the shipped catalog and never raises or falls back to Spanish.
- Empty locale variables and `C`/`POSIX` keep the Spanish fallback; a set `LANGUAGE` list picks the first supported entry.
- A missing translation key falls back exact tag, base language, English, key; a missing plural variant falls back to `other`, then English, then the key.
- A catalog string containing a character absent from the bitmap font at any size fails the validator; so does U+202F, U+2020 or a control character.
- Existing devices with no new settings keep working: `ui.language: auto` resolves from the environment as before, and `config.yaml` with `language: en` or `es` still loads.

---

## Wave 1 (parallel)

### Task 1: i18n core, formatting tables and language plumbing

**Files:**
- Create: `i18n/languages.json`, `i18n/format.py`, `tests/test_format.py`
- Modify: `i18n/__init__.py`, `core/settings.py`, `core/config.py`, `core/commands.py`, `core/app.py`, `main.py`, `agent.py`, `core/settings_controller.py`, `ui/sdl_ui.py`, `tests/test_i18n.py`, `tests/test_config.py`, `tests/test_commands.py`, `tests/test_settings_controller.py`

**Interfaces:**
- Produces in `i18n`:
  - `SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "it", "pt-BR")`
  - `LANGUAGE_NAMES: dict[str, str]` loaded from `i18n/languages.json` (`English`, `Español`, `Français`, `Deutsch`, `Italiano`, `Português (Brasil)`).
  - `normalize_language_tag(value: str) -> str | None`: strips `.charset` and `@modifier`, replaces `_` with `-`, lowercases the language and uppercases a two-letter region; returns the supported tag (`pt`, `pt-PT`, `pt_BR`, `pt-BR` -> `pt-BR`; `fr-CA` -> `fr`; `de-AT` -> `de`; `it-CH` -> `it`; `es-419` -> `es`); `C`, `POSIX`, empty and unknown tags return `None`.
  - `resolve_initial_language(setting, env=None) -> tuple[str, bool]`: explicit supported tag -> `(tag, True)`; `"auto"`/empty/None -> read `LANGUAGE` (colon list, first supported), then `LC_ALL`, `LC_MESSAGES`, `LANG`, skipping empty values; normalize; unset/`C`/`POSIX`/unknown -> `("es", False)`; a resolved tag -> `(tag, False)`; an explicit unsupported value raises `ValueError`.
  - `Translator(default_lang="en", *, env=None, keywords=None, fixed=False)`; `keywords` accepted and ignored; `language`, `fixed`, `available_languages()`, `set_language(lang)` (supported tag or normalized variant -> fixed; `"auto"` -> resolve env, not fixed), `t(key, **kwargs)`, `tn(key, count, **kwargs)` selecting `key.one`/`key.other` through `plural_category`, `units() -> dict[str, str]` reading `units.b`, `units.kib`, `units.mib`, `units.gib`, `units.tib`, `units.mb`. Catalogs load lazily per language; a missing catalog file falls back to English; fallback chain exact tag, base language, English, key. `observe_user_text`, `is_natural_text`, `detect_language`, `enable_auto`, the `AUTO_*` constants and the cue tables are removed.
- Produces in `i18n.format`: `SEPARATORS`, `plural_category(lang, count)`, `format_int(value, lang="en")`, `format_decimal(value, lang="en", digits=1)`, `format_percent(value, lang="en", digits=0)`, `format_size(value, lang="en", *, units=None)`, `format_mb(value, lang="en", *, units=None)`, `format_duration(seconds, lang="en")`, `format_speed(bytes_per_second, lang="en", *, units=None)`, `format_date(timestamp, lang="en")`, `format_time(moment, lang="en")`. Values: `en` `(",", ".")`; `es` `(".", ",")`; `fr` `("\u00a0", ",")`; `de/it/pt-BR` `(".", ",")`; `es`/`it` do not group four-digit numbers; `es`/`fr`/`de` use U+00A0 before `%`; `format_size` is IEC (`B`, `KiB`, `MiB`, `GiB`, `TiB`; French caller passes `Kio...`); `format_date` parses the stored ISO-8601 timestamp, converts to local time and returns a short numeric date and 24-hour time (`en` 12-hour with U+00A0 before AM/PM); `format_time` returns `HH:mm` (`en` `h:mm\u00a0AM`).
- `core/settings.LANGUAGES` and `LANGUAGE_NAMES` become aliases of the `i18n` values; the `chr(0x00F1)` construction is removed.
- `core/config.py` `ui.language` enum: `auto` plus `SUPPORTED_LANGUAGES`; overrides `lang`: `SUPPORTED_LANGUAGES`. `main.py --lang` choices from `SUPPORTED_LANGUAGES`. `core/commands.py` `/lang` accepts `auto` and every normalized tag. `agent.py` rule 1 no longer names two languages. `core/app.py` builds `Translator(cfg.ui.language, env=os.environ, fixed=cfg.ui.language in SUPPORTED_LANGUAGES)` and removes the `observe_user_text` block; `/lang auto` resolves through `resolve_initial_language("auto")` and applies the resolved tag. `ui/sdl_ui.apply_language("auto")` keeps resolving through `resolve_initial_language`. `core/settings_controller._apply_language` uses `translator.language` after applying.

- [ ] **Step 1: Write the failing tests** in `tests/test_format.py` and rewrite the affected parts of `tests/test_i18n.py`

`tests/test_format.py`:
- `test_plural_one_follows_the_language`: 0 is "one" for fr and pt-BR and "other" for en/es/de/it; 1 "one" everywhere; 2 "other" everywhere.
- `test_format_int_grouping_per_language`: 1234567 -> `1,234,567` en; `1.234.567` es/de/it/pt-BR; `1\u00a0234\u00a0567` fr.
- `test_four_digit_grouping_is_suppressed_in_spanish_and_italian`: 1000 -> `1000` es/it, `1,000` en, `1.000` de/pt-BR, `1\u00a0000` fr.
- `test_format_percent_spacing`: 42 -> `42%` en/it/pt-BR, `42\u00a0%` es/fr/de; `format_percent(93.5, "es", digits=1) == "93,5\u00a0%"`.
- `test_format_size_units_and_decimals`: `format_size(512, "es") == "512 B"`; `format_size(1536, "es") == "1,5 KiB"`; `format_size(1536, "fr", units={"kib": "Kio"}) == "1,5 Kio"`; `None`/negative -> `?`.
- `test_format_mb_uses_grouping_and_catalog_unit`: `format_mb(2048, "de") == "2.048 MB"`.
- `test_format_duration_and_speed`: `format_duration(45, "en")`, `format_duration(125, "en")` in minutes; `format_speed(1536, "de")`.
- `test_format_date_and_time_per_language`: fixed UTC timestamp with `TZ=UTC` -> numeric date per language, `15:07` for es/de/it/fr/pt-BR and `3:07\u00a0PM` for en; invalid input returns the stripped original.

`tests/test_i18n.py` (rewrite for the new behavior, drop the auto-switch and detection tests):
- `test_constants_match_specification`: six tags, `available_languages()`, endonyms present for every tag.
- `test_normalize_language_tag_variants`: cases above plus `C`, `POSIX`, `""`, `xx`.
- `test_resolve_initial_language_env_order_and_fallback`: explicit tag fixed; `LANGUAGE="de:en"` -> de; `LC_ALL="pt_BR.UTF-8"` -> pt-BR; `fr_FR.UTF-8` -> fr; empty variables skipped; `C`/unset -> `("es", False)`; unsupported explicit setting raises.
- `test_lazy_catalog_loading`: a fresh `Translator("en")` does not load `fr`; after `set_language("fr")` the French catalog is used when present and English keys fill missing ones.
- `test_plural_lookup_falls_back_to_other_then_english`: with a temporary catalog set.
- `test_set_language_auto_resolves_without_fixing`: patched env.
- keep updated: fallback to English then key, voseo test, help positional labels, keyboard layer labels, commands schema, keywords schema.

`tests/test_config.py`: `ui.language` accepts `fr`, `de`, `it`, `pt-BR`; an unknown value such as `xx` is still rejected. `tests/test_commands.py`: `/lang fr` and `/lang pt-BR` are accepted; `/lang xx` is usage. `tests/test_settings_controller.py`: the flag-override test may use `fr` now; `auto` leaves translator language and predictor language equal.

- [ ] **Step 2: Run and see them fail**

Run: `python3 -m pytest -q tests/test_format.py tests/test_i18n.py tests/test_config.py tests/test_commands.py tests/test_settings_controller.py`
Expected: failures on missing `i18n.format`, missing `normalize_language_tag`, two-language constants, `SUPPORTED_LANGUAGES`.

- [ ] **Step 3: Implement** the interfaces above.

- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_format.py tests/test_i18n.py tests/test_config.py tests/test_commands.py tests/test_settings_controller.py tests/test_policy.py`
Expected: all pass.

### Task 2: Font generator and the nine new glyphs

**Files:**
- Create: `tools/gen_font.py`, `data/ui_font.OFL.txt`
- Modify: `data/ui_font.bin`
- Test: `tests/test_font.py`
- Note: `tests/test_policy.py` gains the `tools/gen_font.py` PIL exception in Task 5 of this wave; do not edit that file.

**Interfaces:**
- Consumes: the `KRF2` container read by `ui/font.py` (`_FONT_HEADER` `<HHHHI`, glyph records `<IHhhHHH` header then `pixel_count * 3` bytes) and the JetBrains Mono TTFs in `/usr/share/fonts/truetype/jetbrains-mono/` (`JetBrainsMono-Regular.ttf` for `small` 13 px and `normal` 16 px, `JetBrainsMono-Bold.ttf` for `bold` 16 px, `title` 22 px and `huge` 38 px).
- Produces: `tools/gen_font.py` CLI `python3 tools/gen_font.py [--source PATH] [--output PATH] [--check]`. It parses the existing container, copies every stored glyph record byte for byte, rasterizes only codepoints not already present from `ADDITIONAL_CODEPOINTS = (0x2018, 0x2019, 0x201A, 0x201C, 0x201D, 0x201E, 0x2039, 0x203A, 0x1E9E)`, and writes the container with the same face order and header metrics. `--check` prints how many re-rasterized existing glyphs match the stored records and exits 0; mismatches are a warning, not a failure.

- [ ] **Step 1: Write the failing tests** in `tests/test_font.py`

- `test_existing_glyphs_are_byte_identical_after_generation`: build into a temp file and compare all records of the 324 original codepoints.
- `test_new_codepoints_exist_in_all_five_fonts`: the nine codepoints present in `small`, `normal`, `bold`, `title`, `huge` with `advance >= 1`.
- `test_font_loads_and_measures_new_text`: `get_font("normal").text_width` of `„“”’…` is positive and no glyph falls back to `?`.
- `test_ui_font_blob_contains_the_new_codepoints`: read `data/ui_font.bin` directly.

- [ ] **Step 2: Run and see them fail** (`AttributeError`/missing codepoints).

- [ ] **Step 3: Implement `tools/gen_font.py`** and run it to regenerate `data/ui_font.bin`. Copy the JetBrains Mono license text into `data/ui_font.OFL.txt` (source: `/usr/share/doc/fonts-jetbrains-mono/copyright` or the upstream OFL text).

- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_font.py tests/test_sdl_ui.py`
Expected: all pass; `data/ui_font.bin` grows by a few KB.

### Task 3: Catalog template delta (en, es) and rules tests

**Files:**
- Modify: `i18n/en.json`, `i18n/es.json`
- Create: `tests/test_i18n_catalog.py`

**Interfaces:**
- Consumes: the existing catalogs (366 leaf keys each) and the rule that every key has the same placeholders in both languages.

- [ ] **Step 1: Apply the key changes** to both catalogs

New keys:

| Key | English | Spanish |
|---|---|---|
| `units.b` | B | B |
| `units.kib` | KiB | KiB |
| `units.mib` | MiB | MiB |
| `units.gib` | GiB | GiB |
| `units.tib` | TiB | TiB |
| `units.mb` | MB | MB |
| `download.success_files.one` | Saved {count} file to {path}. | Se guardó {count} archivo en {path}. |
| `download.success_files.other` | Saved {count} files to {path}. | Se guardaron {count} archivos en {path}. |

Changed templates (remove the old `download.success_files` string key):

| Key | English | Spanish |
|---|---|---|
| `space.summary` | Free: {free}. Required: {required}. Reserve: {reserve}. | Libre: {free}. Necesario: {required}. Reserva: {reserve}. |
| `space.insufficient` | Not enough free space: missing {missing}. | No hay espacio libre suficiente: faltan {missing}. |
| `download.insufficient_space` | Not enough free space: missing {missing}. | No hay espacio libre suficiente: faltan {missing}. |
| `warnings.large_file` | The file is large ({size}; limit {limit}). | El archivo es grande ({size}; límite {limit}). |
| `warnings.disk_usage` | Disk usage is above 90% ({percent}). | El uso del disco supera el 90 % ({percent}). |
| `progress.percent` | {percent} | {percent} |
| `canvas.disk` | Disk {percent} | Disco {percent} |
| `progress.download` | {percent} · {downloaded}/{total} · {speed} · {eta} | {percent} · {downloaded}/{total} · {speed} · {eta} |
| `progress.speed` | {speed} | {speed} |
| `progress.eta_seconds` | {eta} | {eta} |
| `language.usage` | Usage: /language en\|es\|fr\|de\|it\|pt-BR\|auto. | Uso: /idioma en\|es\|fr\|de\|it\|pt-BR\|auto. |
| `language.current` | Interface language: {language}. | Idioma de la interfaz: {language}. |
| `language.changed` | Interface language changed to {language}. | Idioma de la interfaz cambiado a {language}. |
| `language.auto` | Interface language set to {language}. | Idioma de la interfaz: {language}. |
| `help.body` | update the `/language` list to `en\|es\|fr\|de\|it\|pt-BR\|auto` and mention the six languages | same in Spanish voseo |

`language.auto_enabled`, `language.fixed` and `language.auto_unavailable` stay unchanged.

- [ ] **Step 2: Write `tests/test_i18n_catalog.py`**

- `test_units_and_plural_keys_exist_in_both_catalogs`
- `test_templates_carry_no_english_units_or_percent_words`: the listed templates contain none of `bytes`, `percent`, ` MB`, `%` (except the literal 90% rule inside a sentence is allowed only as `90%` without a placeholder suffix; assert `"{percent}%"` and `"{missing_bytes}"` are absent).
- `test_english_and_spanish_placeholders_match_for_every_key` (reuses the placeholder regex)
- `test_help_body_lists_all_six_language_tags`
- `test_spanish_catalog_keeps_voseo` (the existing required forms still present)

- [ ] **Step 3: Run and see them fail** (`tests/test_i18n_catalog.py`).

- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_i18n_catalog.py tests/test_policy.py`
Expected: all pass.

### Task 4: Pan-European accents layer

**Files:**
- Modify: `ui/keyboard.py`, `ui/sdl_views.py`, `tests/test_keyboard.py`

**Interfaces:**
- `ui.keyboard.ACCENTS` becomes the 26-character tuple `á à â ä ã ç é è ê ë í ì î ï ñ ó ò ô ö õ ú ù û ü ß œ`.
- `_GRID_COLUMNS["accents"] = 7` in `ui/keyboard.py` and `ui/sdl_views.py` (same value).

- [ ] **Step 1: Write the failing tests** in `tests/test_keyboard.py`

- update the accents equality test to the 26 glyphs (include `á` first)
- `test_accents_layer_fits_the_640x480_keyboard`: render the accents layer through `SdlUI` at 640x480 and assert every key button has height at least 36 px and stays above the footer rule (`FOOTER_RULE_Y`)
- extend `tests/test_ui.py` terminal grid tests to the new accents count: the accents layer paginates at 60x20 and fits in 40x12 without line overflow.

- [ ] **Step 2: Run and see them fail** (`tests/test_keyboard.py -k accents`).

- [ ] **Step 3: Implement** the tuple and the column count.

- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_keyboard.py tests/test_ui.py tests/test_sdl_ui.py`
Expected: all pass.

### Task 5: Catalog validator and policy allowlist

**Files:**
- Create: `scripts/check_i18n.py`, `tests/test_check_i18n.py`
- Modify: `tests/test_policy.py`

**Interfaces:**
- `scripts/check_i18n.py` CLI (stdlib only): `python3 scripts/check_i18n.py [--lang TAG]... [--require-all] [--root DIR]`; default checks every catalog of `SUPPORTED_LANGUAGES` that exists under `i18n/`; exit 0 when clean, 1 with one `path: key: problem` line per failure. Checks: valid UTF-8 without BOM; key parity against `en`; placeholder parity; no empty value; no value equal to English unless the key is in `UNTRANSLATABLE` (`units.*`, `progress.percent`); forbidden characters (`U+202F U+2007 U+2009 U+2011 U+2060 U+00AD U+2028 U+2029`, C0/C1 controls); NFC; plural keys (a key ending in `.one` has a sibling `.other` and the reverse); no stray braces; no emoji ranges; glyph coverage against `data/ui_font.bin` at the five sizes; width budgets: `canvas.home.search/history/exit/settings` at most 123 px in `normal`, `hints.settings_*` at most the footer line width with four other hints pending later — instead only assert `canvas.home.settings` (the tightest fixed box in M1).
- Expose `validate(root, langs=None, require_all=False) -> list[str]` for tests.
- `tests/test_policy.py`: every `i18n/<tag>.json` except `en.json` may hold non-English text (`is_spanish_allowed`); `tools/gen_font.py` may import `PIL` (`IMPORT_WHITELIST`); update `test_allowlist_paths`.

- [ ] **Step 1: Write failing tests** in `tests/test_check_i18n.py` using temporary roots: clean pair passes; missing key, wrong placeholder, empty value, forbidden character, decomposed accent (non-NFC), orphan `.one`, missing glyph, non-English identical string, width overflow each fail with the expected message.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement the validator and the policy edits.**
- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_check_i18n.py tests/test_policy.py && python3 scripts/check_i18n.py`
Expected: all pass.

---

## Wave 2 (after wave 1)

### Task 6: Localized formatting at the call sites and M1 residuals

**Files:**
- Modify: `utils/text.py`, `ui/sdl_ui.py`, `ui/sdl_views.py`, `ui/terminal_ui.py`, `core/app.py`, `main.py`, `core/settings_controller.py`
- Test: create `tests/test_format_calls.py`; update `tests/test_cli.py`, `tests/test_ui.py`, `tests/test_sdl_ui.py` where they assert the old templates

**Interfaces:**
- Consumes `i18n.format` (Task 1), `Translator.tn` and `Translator.units`, and the templates of Task 3.
- `utils.text.human_size(n, lang="en", *, units=None)` delegates to `format_size`; existing one-argument calls stay valid.
- A small helper `format_size_for(translator, n)` and `format_mb_for(translator, n)` may live in `utils.text` (they call `format_size(n, translator.language, units=translator.units())`).

- [ ] **Step 1: Write failing tests** in `tests/test_format_calls.py` with `Translator("es")` and `Translator("en")`: history entry date is a localized date; space summary and insufficient space pass localized sizes; large-file and disk-usage warnings pass localized sizes and percentages; progress strings use localized percent, size, speed and duration; `download.success_files` picks one/other through `tn` (1 file vs 2 files).
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Update the call sites**
  - `ui/sdl_ui.py`: `_confirmation_warnings` large-file (`format_mb`), disk usage (`format_percent`), space rows (`format_size`), history date (`format_date`), progress lines (`format_percent`, `format_size`, `format_speed`, `format_duration`).
  - `ui/sdl_views.py`: header disk chip (`format_percent`), confirm free-space rows and progress (`format_size`, `format_percent`, `format_speed`, `format_duration`), selection sizes (`format_size`).
  - `ui/terminal_ui.py`: same formatters in its confirmation, progress, history and space renderers.
  - `core/app.py`: `download.success_files` through `translator.tn("download.success_files", len(files), count=len(files), path=...)`.
  - `ui/settings_controller.py`: large-file choice labels through `format_mb`.
  - M1 residual (a): `main.py` `--preview` language value is `args.lang or settings.language or cfg.ui.language or "auto"`.
  - M1 residual (b): `core/app.py` updates `command_ctx.language = translator.language` right before executing a slash command (not inside `_set_cfg`).
- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_format_calls.py tests/test_cli.py tests/test_ui.py tests/test_sdl_ui.py tests/test_policy.py`
Expected: all pass.

---

## Wave 3 (parallel, after wave 2)

Shared rules for Tasks 7, 8, 9 and 10: translate every leaf of the final `i18n/en.json` into the language; keep the same JSON shape (nested objects, UTF-8, two-space indent, LF, trailing newline) and the same placeholder names in every value; the validator `python3 scripts/check_i18n.py --lang <tag>` must pass with no failure (fix any width failure it reports); endonyms, theme names, keycap labels, `/language` tags and the words `ROM`, `DAT`, `API`, `URL`, `BIOS` are never translated; no emoji, no `U+202F`, no control characters; text is NFC; the register follows the spec Appendix C; a key that is identical to English is allowed only for `units.*` and `progress.percent`.

### Task 7: French catalog (`i18n/fr.json`)

**Files:**
- Create: `i18n/fr.json`, `tests/test_locale_fr.py`

**Interfaces:**
- Consumes: `i18n/en.json`, spec Appendix C, `scripts/check_i18n.py --lang fr`.
- French rules: imperative or `vous`, never `tu`; apostrophe `’` (U+2019); quotes `« … »` with U+00A0 inside; U+00A0 before `; : ! ?` and `%`; units `Kio`, `Mio`, `Gio`, `Tio` (`units.kib` -> `Kio`, `units.mib` -> `Mio`, `units.gib` -> `Gio`, `units.tib` -> `Tio`); `settings.on/off` = `OUI`/`NON`; `settings.large_file_value` = `{size} Mo`; `canvas.home.settings` = `Réglages`; `settings.language_auto` = `Auto`; `register`: no `tu` forms.

- [ ] **Step 1: Write the catalog** from `i18n/en.json`.
- [ ] **Step 2: Write `tests/test_locale_fr.py`**: key set equals English, no empty values, at least six spot values (settings title, on/off, language row, help body with six tags, units), French typography spot checks (a value containing `«` and `’`), `canvas.home.settings == "Réglages"`.
- [ ] **Step 3: Verify**

Run: `python3 scripts/check_i18n.py --lang fr && python3 -m pytest -q tests/test_locale_fr.py tests/test_policy.py`
Expected: all pass.

### Task 8: German catalog (`i18n/de.json`)

**Files:**
- Create: `i18n/de.json`, `tests/test_locale_de.py`

**Interfaces:**
- Consumes: `i18n/en.json`, spec Appendix C, `scripts/check_i18n.py --lang de`.
- German rules: avoid the second person (impersonal or infinitive); where a direct address is unavoidable use `du`; quotes `„…“`; `settings.on/off` = `AN`/`AUS`; units `KB`, `MB`, `GB`; `settings.large_file_value` = `{size} MB`; `canvas.home.settings` = `Optionen` (Einstellungen does not fit 123 px); `settings.language_auto` = `Auto`; `settings.confirm_cancel` = `Abbrechen`.

- [ ] **Step 1: Write the catalog** from `i18n/en.json`.
- [ ] **Step 2: Write `tests/test_locale_de.py`**: key set equals English, no empty values, at least six spot values, `AN`/`AUS`, no `Sie`/`du` address in settings labels, one value containing `„` and `“`, `canvas.home.settings == "Optionen"`.
- [ ] **Step 3: Verify**

Run: `python3 scripts/check_i18n.py --lang de && python3 -m pytest -q tests/test_locale_de.py tests/test_policy.py`
Expected: all pass.

### Task 9: Italian catalog (`i18n/it.json`)

**Files:**
- Create: `i18n/it.json`, `tests/test_locale_it.py`

**Interfaces:**
- Consumes: `i18n/en.json`, spec Appendix C, `scripts/check_i18n.py --lang it`.
- Italian rules: `tu` or infinitive; `settings.on/off` = `SÌ`/`NO`; units `KB`, `MB`, `GB`; `settings.large_file_value` = `{size} MB`; `canvas.home.settings` = `Impostazioni`; `settings.language_auto` = `Auto`.

- [ ] **Step 1: Write the catalog** from `i18n/en.json`.
- [ ] **Step 2: Write `tests/test_locale_it.py`**: key set equals English, no empty values, at least six spot values, `SÌ`/`NO`, `canvas.home.settings == "Impostazioni"`.
- [ ] **Step 3: Verify**

Run: `python3 scripts/check_i18n.py --lang it && python3 -m pytest -q tests/test_locale_it.py tests/test_policy.py`
Expected: all pass.

### Task 10: Brazilian Portuguese catalog (`i18n/pt-BR.json`)

**Files:**
- Create: `i18n/pt-BR.json`, `tests/test_locale_pt_br.py`

**Interfaces:**
- Consumes: `i18n/en.json`, spec Appendix C, `scripts/check_i18n.py --lang pt-BR`.
- Brazilian Portuguese rules: `você`; quotes `“…”`; `settings.on/off` = `SIM`/`NÃO`; units `KB`, `MB`, `GB`; `settings.large_file_value` = `{size} MB`; `canvas.home.settings` = `Ajustes` or `Configurações` if it fits 123 px (it does not in `normal` at 14 px monospace: 13 characters; use `Ajustes`); `settings.language_auto` = `Automático` or `Auto`; endonyms stay in their own language.

- [ ] **Step 1: Write the catalog** from `i18n/en.json`.
- [ ] **Step 2: Write `tests/test_locale_pt_br.py`**: key set equals English, no empty values, at least six spot values, `SIM`/`NÃO`, one value containing `“` and `”`, `canvas.home.settings == "Ajustes"`.
- [ ] **Step 3: Verify**

Run: `python3 scripts/check_i18n.py --lang pt-BR && python3 -m pytest -q tests/test_locale_pt_br.py tests/test_policy.py`
Expected: all pass.

---

## Wave 4 (after wave 3)

### Task 11: Six-language contract tests and documentation

**Files:**
- Modify: `tests/test_i18n.py`, `README.md`, `tests/test_docs.py`

**Interfaces:**
- Consumes: all six catalogs, `i18n.LANGUAGE_NAMES`, `i18n.format`, the validator.

- [ ] **Step 1: Write the failing tests**
  - `test_all_six_catalogs_exist_with_identical_keys_and_placeholders`
  - `test_every_character_of_every_catalog_has_a_glyph_at_every_size` (all six)
  - `test_endonyms_cover_all_supported_languages`
  - `test_home_action_and_settings_labels_fit_in_all_six_languages`: `canvas.home.search/history/exit/settings` at most 123 px in `normal`; `settings.*` row labels fit the 300 px label column; `hints.settings_*` fit the footer width
  - `test_validator_is_clean_on_the_repository`: `i18n_check.validate(ROOT, require_all=True) == []`
  - the voseo test stays only for `es`; the help/hints positional tests are generalised so every non-English catalog keeps localized labels and `canvas.buttons.*` are `A/B/Y/X` everywhere.
- [ ] **Step 2: Run and see them fail** (then fix any catalog widths or labels the new budgets reveal).
- [ ] **Step 3: Update `README.md`** and the docs tests:
  - `## Status of this version`: six languages with automatic detection of the system locale and explicit selection in the menu, no automatic switching.
  - Languages subsection: list the tags and endonyms, env variables order, `--lang` six choices, `/language` six tags; number/date/size conventions (French `Ko/Mo/Go`, numeric dates, 24-hour clock with 12-hour English); translation rules and the validator command.
  - Canvas controls: settings Language row lists six languages; on-screen keyboard accents layer covers the pan-European set.
  - Update the `## CLI flags` rows for `--lang` and the quick-command `/lang` row.
  - Update `tests/test_docs.py` contract tokens accordingly (keep every existing required token).
- [ ] **Step 4: Verify**

Run: `python3 -m pytest -q tests/test_i18n.py tests/test_docs.py tests/test_policy.py tests/test_check_i18n.py && python3 scripts/check_i18n.py --require-all`
Expected: all pass.

---

## Integration (orchestrator)

- [ ] Run `python3 -m pytest -q`; compare with the M1 count (1504).
- [ ] Run `python3 main.py --preview /tmp/opencode/m2-preview-<lang>` for each of the six languages and look at the home, settings, keyboard (accents layer) and confirmation images.
- [ ] Check `python3 main.py --check` still exits 0/1 as before with `--lang` values.
- [ ] Commit the wave.
