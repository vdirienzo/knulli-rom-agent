# M4: Resumable downloads and history actions — Implementation Plan

Status: implemented (2026-12-22); device verification of resume and history
actions remains pending.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop losing long downloads: a deterministic partial path, keeping `.part` + `.meta` on cancel and transient failures, resume detection in the confirmation, and a selectable history panel that can download again or delete an entry without touching ROM files.

**Architecture:** `tools/download.py` owns the deterministic partial path, the keep/delete classification of download outcomes (`DownloadResult.keep_partial`), the resume warning and the space subtraction in `prepare_download`; `ui/sdl_views.py`/`ui/sdl_ui.py` render and handle the selectable history panel; `core/app.py` supplies the delete and redownload callbacks; catalogs gain the M4 keys.

**Tech Stack:** Python >= 3.10, standard library for app code, SDL2 via `ctypes`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-22-settings-themes-i18n-design.md` sections 3, 3.1 item 6, 11, 12, 14, 15, Appendix A.

## Global Constraints

- English only in `.py` files and docs, except `i18n/<tag>.json` catalogs. No emojis anywhere.
- Python 3.10 floor; app imports stdlib + `rich` + local modules; `scripts/` stdlib only.
- `config.yaml` never written by the app; `--dry-run` writes nothing (resume logic must not create, modify or delete partials in dry-run; the existing dry-run path returns before downloading).
- No unbounded caches; `tests/test_policy.py`, `tests/test_docs.py`, `scripts/check_i18n.py --require-all` green at every wave end.
- Tasks of one wave run in parallel; never run `git` in a task.

## Review Focus

- After a cancel or a transient network failure the `.part` and `.meta` remain in the temp dir and a new attempt for the same URL/destination resumes from the recorded bytes (206 with the same validator); a 200 response still restarts from zero; integrity/terminal failures delete both files.
- The stale sweeper (`cleanup_stale_partials`) still removes old partials; `discard_partial_downloads` removes them on request.
- The resume warning (`resume:NN`) appears in the confirmation only when a valid matching partial exists, and the space check subtracts the bytes already on disk.
- Redownloading a history entry goes through the normal confirmation, registers the URL for the turn and never bypasses the approval gate; an entry without a usable URL/system shows `history.error_redownload`; deleting an entry removes the record only, never ROM files.

---

## Wave 1 (parallel)

### Task 1: Resume engine (stable partial path, keep/delete outcomes, resume warning and space)

**Files:**
- Modify: `core/models.py`, `tools/download.py`
- Test: `tests/test_download.py`

**Interfaces:**
- `DownloadResult` gains `keep_partial: bool = False` (internal; not in `to_dict()`).
- `tools/download.py` exports `partial_base_path(temp_dir, url, destination, filename) -> Path` returning `Path(temp_dir) / f"{sha256((url + '\0' + str(destination)).encode('utf-8')).hexdigest()[:16]}-{filename}"` (the value `execute_download` passes to `download()` as `dest_path`, so `download()` appends `.part` and `.meta`). `destination` is the final ROM path `Path(plan.dest_dir) / plan.filename`.
- `download()` classification: cancelled results and transient endings (network error/timeout, HTTP 408/429/5xx after retries are exhausted, incomplete body after retries, stall) set `keep_partial=True` and keep `.part` + `.meta` (sync meta bytes before returning); terminal/integrity endings (`url_not_allowed`, invalid arguments/size, 401/403/404/410, incoherent 416, failed magic check, checksum mismatch after the one restart, size mismatch, empty file, too large, unsupported) set `keep_partial=False` and delete both files as today.
- `execute_download` uses `partial_base_path(...)` instead of the random `dl-<uuid>-<name>`; when the result is not `done`, it leaves `<tmp_path>.part` and `<tmp_path>.meta` in place when `dl.keep_partial` is true (including cancelled), and keeps cleaning as today otherwise. Extraction/finalize cleanup rules unchanged.
- `prepare_download`: computes the same base path; when `<base>.part` is a regular file and `<base>.meta` is valid with matching URL (and matching expected size when both are known), appends `resume:{percent}` to `warnings` (`percent` = `int(100 * bytes / expected)` clamped 0..100 when expected > 0, else 0) and passes `max(0, (size_value or 0) - bytes_on_disk)` as the download size to `check_space`.
- Update `tests/test_download.py`: replace assertions that cancel deletes partials with the keep semantics; add tests for stable naming, resume across two `execute_download` calls, keep on transient/network failure after retries, delete on checksum mismatch/404/416/magic failure, `prepare_download` `resume:` warning and reduced space requirement.

- [ ] Write failing tests first for the new helper, keep/delete classification, stable path and `prepare_download` behavior; run and see them fail.
- [ ] Implement the changes; update the existing tests that assert old cleanup-on-cancel behavior.
- [ ] Verify `python3 -m pytest -q tests/test_download.py tests/test_dry_run_flow.py tests/test_policy.py`.

### Task 2: M4 catalog keys (English and Spanish)

**Files:**
- Modify: `i18n/en.json`, `i18n/es.json`
- Test: `tests/test_i18n_catalog.py`

**Interfaces:** add these keys (matching placeholders, nested in the right sections, Spanish voseo):

| Key | English | Spanish |
|---|---|---|
| `resume.available` | A partial download exists ({percent}). It will be resumed. | Existe una descarga parcial ({percent}). Se reanudará. |
| `history.action_redownload` | Download again | Descargar de nuevo |
| `history.action_delete` | Delete from history | Borrar del historial |
| `history.action_cancel` | Cancel | Cancelar |
| `history.confirm_delete` | Delete this entry from the history? | ¿Borrar esta entrada del historial? |
| `history.done_delete` | Entry deleted. | Entrada borrada. |
| `history.error_redownload` | This entry cannot be downloaded again. | Esta entrada no se puede volver a descargar. |

- [ ] Add the keys and assertions in `tests/test_i18n_catalog.py` (keys exist in both, placeholders, spot values).
- [ ] Verify `python3 -m pytest -q tests/test_i18n_catalog.py tests/test_policy.py` (the six-catalog tests will be red until wave 2 translations land).

---

## Wave 2 (parallel, after wave 1)

### Task 3: Resume warning in confirmations (SDL + terminal)

**Files:**
- Modify: `ui/sdl_ui.py`, `ui/terminal_ui.py`, `tests/test_sdl_ui.py`, `tests/test_ui.py`

**Interfaces:** both `_confirmation_warnings` implementers handle the raw token `resume:<percent>` (covered-set pattern already used in M2): add `resume` to `covered`; for a raw `resume:<int>` payload, format the localized percentage with `format_percent(int_value, translator.language)` and render `translator.t("resume.available", percent=...)`; malformed payloads are sanitized. Add tests in both suites for a plan whose warnings contain `resume:42` (localized message containing "42" and the localized percent sign, no raw `resume:` token), plus a non-numeric payload fallback.

- [ ] Write failing tests, implement, verify `python3 -m pytest -q tests/test_sdl_ui.py tests/test_ui.py tests/test_policy.py`.

### Task 4: French M4 keys (`i18n/fr.json`)

**Files:** modify `i18n/fr.json` and `tests/test_locale_fr.py`.

**Interfaces:** add the seven M4 keys from `i18n/en.json` (`resume.available`, `history.action_redownload`, `history.action_delete`, `history.action_cancel`, `history.confirm_delete`, `history.done_delete`, `history.error_redownload`) with identical placeholders and French rules (imperative/`vous`, `’`, U+00A0 before punctuation and `%`, NFC). Add four spot checks to `tests/test_locale_fr.py` using `\uXXXX` literals. Verify `python3 scripts/check_i18n.py --lang fr` and `python3 -m pytest -q tests/test_locale_fr.py tests/test_policy.py`.

### Task 5: German M4 keys (`i18n/de.json`)

**Files:** modify `i18n/de.json` and `tests/test_locale_de.py`.

**Interfaces:** add the seven M4 keys from `i18n/en.json` with identical placeholders and German rules (impersonal/infinitive, `„…“`, `AN`/`AUS`, NFC). Add four spot checks to `tests/test_locale_de.py` using `\uXXXX` literals. Verify `python3 scripts/check_i18n.py --lang de` and `python3 -m pytest -q tests/test_locale_de.py tests/test_policy.py`.

### Task 6: Italian M4 keys (`i18n/it.json`)

**Files:** modify `i18n/it.json` and `tests/test_locale_it.py`.

**Interfaces:** add the seven M4 keys from `i18n/en.json` with identical placeholders and Italian rules (`tu`/infinitive, `’`, `«…»`, NFC). Add four spot checks to `tests/test_locale_it.py` using `\uXXXX` literals. Verify `python3 scripts/check_i18n.py --lang it` and `python3 -m pytest -q tests/test_locale_it.py tests/test_policy.py`.

### Task 7: Brazilian Portuguese M4 keys (`i18n/pt-BR.json`)

**Files:** modify `i18n/pt-BR.json` and `tests/test_locale_pt_br.py`.

**Interfaces:** add the seven M4 keys from `i18n/en.json` with identical placeholders and pt-BR rules (`você`, `“…”`, `SIM`/`NÃO`, NFC). Add four spot checks to `tests/test_locale_pt_br.py` using `\uXXXX` literals. Verify `python3 scripts/check_i18n.py --lang pt-BR` and `python3 -m pytest -q tests/test_locale_pt_br.py tests/test_policy.py`.

---

## Wave 3 (parallel, after wave 2)

### Task 8: Selectable history panel (SDL UI)

**Files:**
- Modify: `ui/sdl_ui.py`, `ui/sdl_views.py`
- Test: `tests/test_sdl_ui.py`

**Interfaces:**
- New modal state on `SdlUI`: `history_active: bool`, `history_records: list[Any]` (newest first, up to 20 as today), `history_index: int`, `history_menu: dict | None` (`{"index": 0}` while the small action menu is open), `history_confirm: bool`, `history_status: str`; attribute `history_delete_fn: Callable[[int], Any] | None = None` (called with the record's global newest-first index; set by the app wiring) and `take_history_redownload() -> Any | None`.
- When the **History** home action opens the panel: render a list with a highlighted row (cursor, scroll window of 8 rows, scrollbar), a detail block for the selected entry (title, system, size, localized date, path), and hints (Move, Select, Back). Up/Down move with clamp/scroll; L1/R1 page; East opens the small menu with three entries (`history.action_redownload`, `history.action_delete`, `history.action_cancel`), Up/Down move in the menu (clamped), East selects, South closes the menu (back to the list).
- Selecting `history.action_delete` opens a confirmation (`history.confirm_delete`) with Cancel focused by default (same interaction as settings confirmations); confirming calls `history_delete_fn(index)`, sets status `history.done_delete` and removes the entry from the local list (clamping the cursor); a failing callback sets `settings.status_error`. Selecting `history.action_redownload` closes the panel, stores the record for `take_history_redownload()` and returns from `run_prompt` with `""` (like a submitted empty text) so the app loop can consume the request; the panel resets. Selecting `history.action_cancel` closes the menu.
- `modal_active` includes `history_active`; `_request_quit`, `set_busy`, `_close_modals` close it; `render_ui` draws the history view before `info_panel`/home; the terminal UI keeps its read-only history panel.
- The old `show_history(records)` remains for the Terminal UI and for `/history` (SDL can route `/history` to the new panel when records are provided, or keep the read-only info panel — pick one and test it consistently; the home History action must use the selectable panel).
- Tests: opening the panel from Home with records; cursor movement and paging; menu open/select/cancel; delete confirmation default Cancel, confirm calls `history_delete_fn` with the right index and updates the list; cancel leaves list unchanged; redownload closes the panel and `take_history_redownload()` returns the record; empty history shows `history.empty`; quit/busy close the panel; hints fit 612 px in all six languages (no overflow).

- [ ] Write failing tests, implement, verify `python3 -m pytest -q tests/test_sdl_ui.py tests/test_i18n.py tests/test_settings_view.py tests/test_policy.py`.

### Task 9: App wiring for history actions

**Files:**
- Modify: `core/app.py`
- Test: create `tests/test_m4_app.py`

**Interfaces:**
- In `run_app` pass the SDL UI `history_delete_fn` and records provider so the panel's delete calls `state_store.delete_history_entry(index)` (global newest-first index) and returns fresh records after each deletion; `history_records_fn` already exists.
- Main loop: after `text = ui.run_prompt()`, take a pending history redownload (`record = ui.take_history_redownload()` when the UI has it) before the empty-text check: start a new turn id, register the turn id and `provenance.register_user_urls(turn_id, [record.source_url])`, resolve the record's system with `_downloadable_system(record.system, systems)`; if the URL is missing/not allowed or the system is not downloadable print `translator.t("history.error_redownload")` and continue; otherwise call `registry["download_rom"](url=record.source_url, system=system)` and `_print_tool_result(ui, translator, result)`.
- Deleting an entry never touches ROM files; `--dry-run` keeps the store read-only so delete is refused/ignored.
- Tests: scripted SDL backend opens History, selects Delete and confirms, asserts the state history file loses only that record and a ROM file in a temp roms_root is untouched; redownload flow runs the download tool for the stored URL/system with the normal confirmation gate (a cancelled confirmation records nothing) and an entry with an invalid/blocked URL prints `history.error_redownload`.

- [ ] Write failing tests in `tests/test_m4_app.py`, implement, verify `python3 -m pytest -q tests/test_m4_app.py tests/test_m3_app.py tests/test_cli.py tests/test_dry_run_flow.py tests/test_policy.py`.

### Task 10: Documentation for M4

**Files:**
- Modify: `README.md`, `tests/test_docs.py`

**Interfaces:** document resumable downloads (deterministic partial path, cancel/transient failures keep `.part` + `.meta`, integrity/terminal failures delete them, resume warning in confirmation, reduced space requirement, stale cleanup and the discard action) and history actions (selectable panel, Download again goes through the normal confirmation, Delete from history removes the record only; `history.error_redownload`; terminal UI history stays read-only). Update `## Status of this version`, the canvas controls table, the History/Downloads sections and `## Verify on device` rows as needed; extend `tests/test_docs.py` tokens.

- [ ] Write failing doc tests, update README, verify `python3 -m pytest -q tests/test_docs.py tests/test_policy.py`.

---

## Integration (orchestrator)

- [ ] `python3 -m pytest -q` (M3 end: 1720) and `python3 scripts/check_i18n.py --require-all`.
- [ ] Render `python3 main.py --preview` and check the images still build.
- [ ] Commit the waves.
