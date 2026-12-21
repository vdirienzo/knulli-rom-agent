# IA Search and DAT Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Improve Internet Archive search relevance and speed and add No-Intro/Redump DAT normalization, verification, naming and duplicate awareness while keeping the device standard-library only.

**Architecture:** A new `tools/dats.py` module downloads per-system DAT files into `state_dir/dats`, parses them and exposes a compact lookup index. `tools/search.py` builds a stricter Internet Archive query, preselects documents locally with richer search fields, fetches item metadata concurrently and consumes the optional DAT index for query expansion and candidate verification. Runtime wiring passes the DAT store and progress callback; UI views show verification and installed-game warnings.

**Tech Stack:** Python 3.10+ standard library (`urllib`, `concurrent.futures`, `threading`, dataclasses), existing SDL canvas and Rich terminal UI.

**Spec:** `docs/superpowers/specs/2026-12-21-ia-search-dats-design.md`

## Global Constraints

- Python >= 3.10; standard library only; no new runtime dependencies.
- Python code, comments, log messages, config comments and README are English; Spanish only in `i18n/es.json` and existing allowed docs/tests. No emojis anywhere.
- Configuration schema is strict: unknown keys, wrong types and out-of-range values raise `config_error` without echoing values.
- All runtime writes stay under `state_dir`; use local temp files plus `os.replace`, tolerate unsupported fsync errnos, and create nothing during `--version`, `--check`, `--dry-run` or read-only operation.
- Tests run under the network guard: never perform real network calls; inject fakes/loopback and store fixtures under `tests/fixtures/`.
- Existing tool schemas, approval gate, dry-run behavior, confirmation warnings and all existing tests must keep passing.

## Review Focus

- Malformed or unavailable DAT fetch: search still returns candidates, no partial cache file remains, `read_only` never writes.
- Parallel metadata fetch: candidate order follows selected docs, cancellation stops promptly, no thread-unsafe cache/warning mutation.
- Canonical naming: only verified single-ROM direct files with the same extension are renamed; archives, multi-rom games and hash mismatches stay untouched.
- Installed duplicate detection: different regions/revisions warn, another disc of the same game does not, exact filename collision uses the existing collision warning only.
- Unverified candidates and new progress payloads: existing canvas layouts stay within 640x480 and TUI snapshots at 64x28, 60x20 and 40x12 remain valid.

---

### Task 1: DAT parser, store and catalog

**Files:**
- Create: `tools/dats.py`
- Create: `data/dats.json`
- Create: `tests/test_dats.py`

**Interfaces:**
- Consumes: `utils.text.sanitize_filename`, `utils.text.normalize`, app project root convention.
- Produces:
  - `@dataclass(frozen=True) class DatRom(name: str, size: int | None, crc: str | None, md5: str | None, sha1: str | None)`
  - `@dataclass(frozen=True) class DatGame(name: str, region: str | None, serial: str | None, roms: tuple[DatRom, ...])`
  - `class DatError(Exception)`
  - `parse_dat(text: str) -> tuple[DatGame, ...]`
  - `class DatIndex` with `games`, `lookup_hashes(md5=None, sha1=None, crc32=None) -> DatGame | None`, `match_title(query: str, limit: int = 8) -> list[DatGame]`, `title_suggestions(query: str, limit: int = 3) -> list[str]`, `canonical_rom_name(game: DatGame, extension: str) -> str | None`, `base_title(name: str) -> str`, `library_title_key(filename: str) -> str`, and `build_index(games: Iterable[DatGame]) -> DatIndex`
  - `class DatStore(state_dir, *, enabled=True, refresh_days=30, read_only=False, catalog_path=None, clock=time.time, fetch=None, max_file_bytes=8*1024*1024, max_total_bytes=64*1024*1024, timeout_s=20)` with `get_index(system: str) -> DatIndex | None`
- Catalog `data/dats.json`: `schema_version: 1`, `source_ref: "2e90a30e1d9c97d254d4a8cf1a73c0c92a33c6d8"`, `source_base: "https://raw.githubusercontent.com/libretro/libretro-database/"`, `systems` mapping KNULLI names to `{"path": "metadat/no-intro/...dat", "kind": "no-intro"|"redump"}`. Include mappings for the No-Intro/Redump systems present in both `data/systems.json` and the pinned libretro-database tree (78 mappings, including alias systems such as amiga/amiga500/amiga1200 sharing the Amiga DAT and msx/msx1 sharing the MSX DAT; amstradcpc/apple2 have no file at the pinned commit and stay unmapped with plain-search fallback). Every catalog path must be a public `.dat` file under `metadat/no-intro/` or `metadat/redump/` at the pinned commit; alias systems may share an upstream path.

Implementation details:
- Parser tokenizes bare words, quoted strings (backslash escapes), `(` and `)`; skips `//` line comments; ignores top-level `clrmamepro` block; reads `game` blocks with `name`, optional `region`, `serial` and nested `rom` blocks with `name`, `size`, `crc`, `md5`, `sha1`. Reject empty/unterminated quoted strings or unbalanced blocks with `DatError`. Accept CRLF/LF.
- `title` normalization: fold accents/case via `utils.text.normalize`, strip parenthetical/bracket tag groups, replace `&` with `and`, convert standalone roman numeral tokens `ii`, `iii`, `iv`, `vi`, `vii`, `viii`, `ix` to digits, drop punctuation and leading `the`, collapse tokens. `base_title` removes tag groups and returns clean display title. `library_title_key` removes only region/revision/hack-style tags but preserves disc numbers (`disc N`, `disk N`, `cd N`) so different discs differ.
- `match_title`: exact key match ranked first; otherwise entries whose title tokens contain all query tokens, ranked by fewer extra tokens, then canonical name. Limit results; skip entries with empty normalized title.
- `lookup_hashes`: uppercase hex; require every supplied hash to belong to a rom of the returned game when the DAT contains that hash; if hashes disagree return `None`.
- `canonical_rom_name`: return sanitized existing `rom.name` only when the DAT game has exactly one rom with the requested extension (case-insensitive, no leading dot); otherwise `None`.
- Default fetch uses HTTPS-only `urllib.request` with `timeout_s`, checks response is bytes not HTML (`<!doctype`/`<html` rejected), reads at most `max_file_bytes + 1`, validates content contains `clrmamepro` or `game (`; map network/HTTP/SSL errors to `DatError`. Fetch URL is `source_base + quote(source_ref) + "/" + quote(path, safe="/")`.
- Cache: `<state_dir>/dats/<system>.dat`; fresh when mtime age <= `refresh_days * 86400`; if missing/stale and enabled and not read_only attempt fetch, write temp in same dir (`os.replace`, tolerant fsync), prune oldest `.dat` files if total bytes > `max_total_bytes`; on fetch failure use stale valid cache if present; parse failure returns `None`; LRU memory cache max 8 systems keyed by system + file mtime/size. `enabled=False` returns `None`. `read_only=True` never creates dirs/writes/fetches, but may parse an existing fresh cache. `state_dir=None` behaves as read-only with no disk cache.
- Use a lock so `get_index` is safe if called concurrently.

Tests (`tests/test_dats.py`):
- Parser handles quoted escapes, parentheses inside names, CRLF, multi-rom entries, comments; rejects malformed input.
- `match_title` resolves `Street Fighter 2` to `Street Fighter II (...)`, `Zelda Link to the Past` subset match, accented/`&`/`the` equivalences; `title_suggestions` returns unique base titles.
- Hash lookup resolves md5/sha1/crc and rejects conflicting hashes; canonical name only for single-rom same extension.
- `library_title_key` ignores region/revision but distinguishes `(Disc 1)` from `(Disc 2)`.
- Store with injected `fetch`: first `get_index` downloads once using pinned URL; second uses cache; stale file refreshes after clock advance; failed refresh falls back to stale; oversized/HTML fetch leaves no cache file and returns `None`; `enabled=False` no fetch; `read_only=True` does not create state dir or fetch; existing fresh cache parsed read-only; total-size pruning removes oldest files.
- Catalog integrity: all mapped systems exist in `data/systems.json`; all paths unique and end in `.dat` under `metadat/no-intro/` or `metadat/redump/`.

- [ ] Write failing tests in `tests/test_dats.py`.
- [ ] Run `python3 -m pytest tests/test_dats.py -q` and confirm failure.
- [ ] Implement `tools/dats.py` and `data/dats.json`.
- [ ] Run `python3 -m pytest tests/test_dats.py -q` and the full suite.
- [ ] Commit the task.

---

### Task 2: Search configuration, query, preselection, parallel metadata and DAT integration

**Files:**
- Modify: `core/config.py`, `config.yaml`, `tests/fixtures/yaml_cases.json`, `tests/test_config.py`, `core/models.py`, `tools/search.py`, `tests/test_search.py`
- Create: `tests/test_search_dats.py` (facts/DAT integration can live here instead of growing `test_search.py`)

**Interfaces:**
- Consumes: Task 1 `DatIndex`/`DatStore` interface and `data/dats.json` (runtime import of `tools.dats` not required in unit tests; use duck-typed fakes).
- Produces:
  - `SearchConfig` fields at end with defaults `metadata_workers: int = 4`, `dats_enabled: bool = True`, `dats_refresh_days: int = 30`.
  - `RomCandidate` trailing fields `dat_verified: bool = False`, `dat_name: str | None = None`.
  - `build_query(query, system=None, max_chars=256, *, systems=None, aliases=None) -> str`.
  - `ArchiveOrgProvider.search(query, system, region, max_results, cfg, cancel=None, *, dat_titles=None, progress=None)`.
  - `search_roms(query, system, region, cfg, systems, provider=None, *, max_results=None, cancel=None, dat_store=None, progress=None)`.

Implementation details:
- Config: add `metadata_workers` (int 1..8), `dats_enabled` (bool), `dats_refresh_days` (int 1..365) to `_section` allowed tuple and `SearchConfig(...)`; add keys with English comments to `config.yaml`; update `tests/test_config.py` defaults/validation and the full-config expected mapping key in `tests/fixtures/yaml_cases.json`. Preserve existing schema error format.
- `build_query`: escape text as before; core clause `(title:(Q) OR identifier:(Q) OR subject:(Q))`; append alias field clauses for up to the aliases that fit; always append ` AND mediatype:software`. Drop `text:` and `description:` and remove system hints from query. Enforce `max_chars` including suffix; if core clause does not fit, truncate escaped text safely and append suffix. Empty/control-only query returns `""`. Alias strings are cleaned/escaped/deduped and never exceed the budget.
- `_SEARCH_FIELDS = ["identifier", "title", "item_size", "downloads", "mediatype", "subject", "format", "collection"]`.
- `_preselect_docs`: use query tokens minus stopwords/system tokens as before; compute title/identifier/subject/collection token sets; score = query coverage + title overlap + exact title bonus - extra title token penalty + specific system hint bonus (system code and alias token matches in title/identifier/subject; ignore tokens shorter than 3 chars) - bundle penalty - non-software mediatype penalty + small log downloads tie-breaker; deterministic final tie-break by identifier and original index. Missing new fields must behave like empty values (existing fixtures remain valid).
- Provider concurrency/thread-safety:
  - Add `self._lock = threading.RLock()` and `self._sleep_lock = threading.Lock()`; guard cache get/set and LRU mutation, warnings, truncated/cancelled flags, metadata request counter, systems override access. Keep existing behavior/order for `metadata_workers=1`.
  - `list_item_files`: preserve existing signature; delay/sleep serialized with `_sleep_lock`; increment counter under lock; cache operations under lock; do not hold lock during HTTP. Preserve current warning strings and zero extra network for cache hits.
  - `search`: if `cfg.metadata_workers <= 1` or fewer than two selected docs, fetch sequentially; otherwise `ThreadPoolExecutor(max_workers=workers)` with tasks calling `list_item_files`. Preserve candidate build order = `selected` order. Call `progress(done, total)` from the calling thread as each result completes, catching callback exceptions. On cancel/mark_cancelled, cancel pending futures, skip building candidates, return `[]`; keep existing cancellation warnings. Map unexpected task exceptions to `metadata_error: <sanitized>`.
  - Pass `dat_titles` to `build_query(..., aliases=dat_titles)`.
- `search_roms`: if `dat_store` is provided and `system` is set, obtain `index = dat_store.get_index(system)` inside try/except; derive `dat_titles = index.title_suggestions(query_text, limit=3)`; pass `dat_titles` to provider only when its `search` signature accepts it (same introspection style as `cancel`). Pass `progress` through only when accepted (fallback wrapper adapts custom providers that lack it). On valid candidates (after extension/system checks), if index exists and `index.lookup_hashes(md5=candidate.md5, sha1=candidate.sha1)` finds a game, set `dat_verified=True`, `dat_name=game.name`, and if `not candidate.is_archive` and `index.canonical_rom_name(game, ext)` returns a sanitized filename, replace `candidate.filename` with it. Do not alter title/region/regions/disc/url. No lookups when both hashes are missing.
- Update `tests/test_search.py` expectations for new query/fields/preselect ordering (set `metadata_workers=1` in fixtures that assert exact order/sleep/cancel call counts; keep default 4 elsewhere). Add tests:
  - `build_query` test asserts `subject:`, `mediatype:software`, absence of `text:`/`description:`, alias expansion fits and dedupes, truncation safe and within `max_chars` even at 32/64.
  - preselect ranks exact title over popular unrelated items, prefers system hint matches, penalizes non-software mediatype and bundles, preserves original index tie-break.
  - parallel fetch with `metadata_workers=2` and an injected `http_get_json` using a `threading.Barrier(2, timeout=2)` proves concurrent requests; candidate order stays preselected order; progress callback receives final `(total, total)`.
  - cancellation during parallel fetch returns cancelled warnings and no candidates.
  - provider thread-safety test triggers concurrent cache access/lookups and verifies cache max entries respected and warnings deduped.
- `tests/test_search_dats.py` with fake `dat_store` objects and fake provider: provider receives canonical aliases; candidates with matching md5/sha1 get `dat_verified`, `dat_name` and canonical filename; unverified candidate unchanged; archive candidates never renamed; conflicting/missing hashes untouched; custom provider without accepted keywords still works; DatStore errors are swallowed.

- [ ] Update config tests and schema; verify config tests fail then pass.
- [ ] Write/adjust search tests for new query, preselect, concurrency, progress and DAT integration; run to see failures.
- [ ] Implement changes in `core/models.py` and `tools/search.py`.
- [ ] Run `python3 -m pytest tests/test_config.py tests/test_search.py tests/test_search_dats.py -q`, then full suite.
- [ ] Commit the task.

---

### Task 3: Runtime wiring, progress events and installed-game warnings

**Files:**
- Modify: `core/app.py` (runtime wiring, provider reuse and `_format_options`), `core/models.py` (`ToolContext` only), `tools/__init__.py`, `tools/download.py`, `tests/test_download.py`, `tests/test_tool_contracts.py`, `tests/test_sdl_ui.py` or `tests/test_no_llm_flow.py` only if signatures require it.

**Interfaces:**
- Consumes: Task 1 `DatStore`, Task 2 `search_roms(..., dat_store=..., progress=...)`, `RomCandidate.dat_verified`.
- Produces:
  - `ToolContext` optional trailing field `dat_store: Any = None`.
  - Runtime creates `DatStore(cfg.paths.state_dir, enabled=cfg.search.dats_enabled, refresh_days=cfg.search.dats_refresh_days, read_only=dry_run)` when deps does not inject `dat_store`; injectable via `deps["dat_store"]`.
  - Runtime keeps a reusable `ArchiveOrgProvider` across searches when no provider is injected and no custom `http_get_json` dependency is provided (or reuses the injected one); never performs network at creation.
  - `_handle_search_roms` emits progress to the runner: `emit("search", {"stage": "search", "done": done, "total": total, "percent": int(done * 100 / total)})` (percent 0 when total 0), and passes `dat_store` and `progress` to `search_roms` when its signature accepts them (compatibility with monkeypatched fakes).
  - `_format_options` in `core/app.py` passes `dat_verified` and `dat_name` from candidates into `Option` and the fallback `SimpleNamespace`.
  - `prepare_download` appends warning token `installed:<existing_filename>` when no exact filename collision exists but another file in the destination system folder has the same `library_title_key` (from `tools/dats.py`; import inside helper to avoid cycles). Never flag another disc number.
  - Helper in `tools/dats.py` may be extended only by this task if needed for `library_title_key`; coordinate because Task 1 owns that file.

Implementation details:
- `core/app.py`: locate `_initialize_runtime` provider setup; set `ctx.dat_store` from deps or create new store; create persistent provider lazily/without network when no injected provider (use `ArchiveOrgProvider(http_get_json=deps["http_get_json"])` when that dep exists, else `ArchiveOrgProvider()`), assign `ctx.search_provider`; verify tests that inject FakeProvider still win. Keep `--dry-run` read_only and no state writes.
- `tools/download.py`: implement `_installed_title_match(dest_dir, filename) -> str | None` using `library_title_key`; iterate directory entries catching OSError, ignore directories? include game folder names as titles; skip names whose key equals candidate key only when casefold filename differs; skip hidden temp/backup names starting `.`; preserve disc key. Add warning in `prepare_download` only when `existing is None` (no collision). Update tests/test_download.py: same title different region warns; different revision warns; disc 2 with disc 1 present does not warn; exact filename collision emits only collision token; unrelated title no warning; missing dest dir safe.
- Update `tests/test_tool_contracts.py` fake `search_roms` signature to accept `**kwargs` or new keywords and add assertion that handler forwards dat_store/progress and emits progress events with percent. Verify pending candidates, cancellation and dry-run contracts unchanged.
- Tests for runtime wiring: use deps injected fake dat_store/provider to assert store passed and same provider object reused across two searches; dry-run creates no state dir; persistence doesn't create files.

- [ ] Write failing tests for duplicate warning, handler progress/dat_store forwarding and provider reuse.
- [ ] Implement runtime/tool/download changes.
- [ ] Run targeted tests then full suite.
- [ ] Commit the task.

---

### Task 4: UI verification badge, installed warning localization and terminal progress

**Files:**
- Modify: `ui/options.py`, `ui/sdl_ui.py`, `ui/sdl_views.py`, `ui/terminal_ui.py`, `i18n/en.json`, `i18n/es.json`, `tests/test_sdl_ui.py`, `tests/test_ui.py`, `tests/test_i18n.py` only if needed.

**Interfaces:**
- Consumes: `RomCandidate.dat_verified/dat_name` via `Option`; warning token `installed:<filename>`; progress payload with `percent`.
- Produces:
  - `Option` trailing fields `dat_verified: bool = False`, `dat_name: str = ""`; `make_option` copies/maps them (Task 3 already passes them in `_format_options`).
  - i18n keys (en/es): `canvas.dat.badge` ("DAT verified"/"Verificado con DAT"), `warnings.installed` ("Already in library: {filename}"/"Ya está en la biblioteca: {filename}"). Named placeholder parity `{filename}`.
  - SDL selection: card meta includes localized DAT badge when verified; right panel shows canonical DAT name when present (fit/clip safely) and source/badge without changing layout bounds. Unverified options render identically (apart from no extra text).
  - Terminal selection: show `DAT` marker/badge when verified without breaking width geometry at 64x28, 60x20, 40x12.
  - Both confirmation parsers localize raw token `installed:<filename>` into `warnings.installed`; raw token never appears in rendered output. Canvas `_confirmation_warnings` and terminal `_confirmation_warnings` handle it.
  - Terminal `_format_progress_value` appends localized percentage using `progress.percent` when `percent` is provided without `total`/`downloaded` values.
  - Canvas busy already handles `progress` payload `percent`; ensure progress mapping with `done/total/percent` displays percent and bar without crash. Add tests using existing `set_busy`/`show_progress`.
- Update tests:
  - `tests/test_sdl_ui.py`: option propagation of dat fields; verified candidate badge/canonical name text appears when verified and not when false; raw `installed:Old.sfc` renders `translator.t("warnings.installed", filename="Old.sfc")` and not raw token; busy with search progress percent renders localized percent and advances animation; layout text widths still safe (existing checks).
  - `tests/test_ui.py`: Option fields normalize; verified badge visible in selection; installed warning localized in confirmation; progress percent shown without total; geometry test at 64x28/60x20/40x12 still passes; existing snapshots unchanged for unverified options.
  - `tests/test_i18n.py` parity/placeholder checks pick up new keys automatically; verify no Spanish literal in Python.

- [ ] Add failing tests for option propagation, badges, warning tokens and percent progress.
- [ ] Implement options, i18n and both renderers.
- [ ] Run `python3 -m pytest tests/test_sdl_ui.py tests/test_ui.py tests/test_i18n.py -q`, then full suite.
- [ ] Commit the task.

---

### Task 5: Verification, documentation and deployment

**Files:**
- Modify: `README.md`
- Possibly `tests/test_docs.py` only if README contract changes require updating assertions (prefer satisfying existing checks).

Steps:
- [ ] Run full suite `python3 -m pytest -q`; record test count.
- [ ] Real host verification in a temporary directory outside the repo: instantiate `DatStore` with pinned catalog and real fetch, check a mapped system DAT downloads/parses and a known title/hash matches; call `search_roms` against real `ArchiveOrgProvider` for `Metal Gear Solid` (psx) and one numeric/cartridge query, measure elapsed time, verify candidate relevance, canonical/verified flags and no exceptions; capture numbers for README.
- [ ] Update README: search configuration defaults table (`metadata_workers`, `dats_enabled`, `dats_refresh_days`), search behavior paragraph (query fields, parallel metadata, DAT cache path/refresh, canonical naming/verification, installed-game warning, progress), state files list (`dats/` cache), attribution (libretro-database CC-BY-SA 4.0, No-Intro/Redump), tests description, verification table row(s) with only measured results.
- [ ] Run full suite again and `git diff --check`; commit documentation changes.
- [ ] Push `main` to origin; wait for GitHub Actions CI (Python 3.10/3.12/3.14) green.
- [ ] Install on console using `scripts/install_kulli.sh --host root@192.168.100.212` (askpass wrapper), run `scripts/device_smoke.sh`, verify installed files/hashes, run real canvas launch/probe on device if feasible, verify EmulationStation is running and `launch.log` clean; update README verification table with measured device results if changed (commit/push after).
- [ ] Report final summary with checks and any pending physical-device items.
