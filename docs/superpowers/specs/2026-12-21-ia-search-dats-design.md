# IA Search and DAT Integration Design

## Goal

Make Internet Archive searches return relevant ROM candidates quickly, use
No-Intro/Redump DAT metadata to normalize titles, name and verify files, and
warn when a game is already installed in the library. Everything runs on the
KNULLI device with Python 3.10+, the standard library only, exFAT/FUSE-safe
writes and the existing canvas/terminal interfaces.

## Problems confirmed by research

1. The current `build_query` searches `description` and `text`, adds broad
   system aliases with an unqualified `OR`, and has no `mediatype` qualifier.
   For `Metal Gear Solid` on PSX it returned 5,023 results whose top eight by
   download count were unrelated (web crawls, concerts, guides). Restricting
   to title/identifier/subject plus `mediatype:software` and a per-format
   branch returned relevant PSX items.
2. Internet Archive metadata requests take roughly 1.4 to 15 seconds each on
   the server side and are fetched sequentially for up to eight items. The
   provider is also recreated on each search, so its in-memory cache never
   survives between searches.
3. No canonical game database is used: titles and destination names are
   whatever the uploader wrote, files are not checked against No-Intro/Redump
   hashes, and only exact destination filename collisions are detected.

## Scope

### 1. Search configuration

Add three strict `search` keys with defaults:

- `metadata_workers: 4` (range 1-8): concurrent metadata requests.
- `dats_enabled: true` (boolean): enable No-Intro/Redump DAT lookup.
- `dats_refresh_days: 30` (range 1-365): refresh cached DAT files after this
  many days.

Update `core/config.py`, `config.yaml`, README defaults and configuration
tests. Unknown keys remain rejected.

### 2. DAT store (`tools/dats.py`, `data/dats.json`)

`data/dats.json` is a pinned catalog (schema version 1) mapping KNULLI system
names to libretro-database paths and a pinned commit
`2e90a30e1d9c97d254d4a8cf1a73c0c92a33c6d8`. Cover the No-Intro and Redump
systems present in `data/systems.json` (cartridge and disc consoles). Arcade
and unmapped systems fall back to the existing search behavior.

`tools/dats.py` exposes:

- `DatRom`, `DatGame`, `DatIndex` immutable dataclasses.
- `parse_dat(text) -> tuple[DatGame, ...]`: tolerant ClrMamePro parser for
  `game ( name "..." region "..." rom ( name "..." size N crc H md5 H sha1 H ) )`
  with quoted escapes, nested blocks and comments.
- `DatIndex` built from parsed games with:
  - `lookup_hashes(md5=None, sha1=None, crc32=None) -> DatGame | None`.
  - `match_title(query, limit=8) -> list[DatGame]` using folded tokens, roman
    numeral normalization (`II` to `2`), leading `the` removal, and
    parenthetical tag stripping.
  - `title_suggestions(query, limit=3) -> list[str]`: canonical base titles
    for query expansion.
  - `canonical_rom_name(game, extension) -> str | None`: canonical filename
    only for a single matching ROM with the same extension.
- `DatStore(state_dir, *, enabled=True, refresh_days=30, read_only=False,
  catalog_path=None, clock=time.time, fetch=None, max_file_bytes=8 MiB,
  max_total_bytes=64 MiB, timeout_s=20)`:
  - `get_index(system) -> DatIndex | None` with in-memory LRU, disk cache at
    `<state_dir>/dats/<system>.dat`, refresh by age, stale fallback on fetch
    error, bounded HTTPS fetch from the pinned raw.githubusercontent.com path,
    atomic replace with temporary file in the same directory, pruning to the
    total cache limit, and a no-write behavior when `read_only=True` or the
    store is disabled.

All failures degrade to `None`; no DAT error blocks a search or download.
DAT writes follow exFAT rules (no symlinks, local temp plus `os.replace`,
tolerated fsync errors). Dry-run and `--check` never create `state_dir`.

### 3. Internet Archive query and candidate selection (`tools/search.py`)

- `build_query(query, system=None, max_chars=256, *, systems=None,
  aliases=None)` builds:
  `((title:(Q) OR identifier:(Q) OR subject:(Q) [OR alias field clauses]) AND mediatype:software)`
  with Lucene escaping, length cap, deterministic alias expansion and no
  `text:`/`description:` fields. Existing behavior for empty/control input
  stays. Numeric titles rely on `mediatype:software` plus local preselection
  instead of system hints inside the query.
- `_SEARCH_FIELDS` adds `subject`, `format` and `collection` for local
  preselection.
- `_preselect_docs` ranks the fetched docs using query/title token coverage,
  title/identifier/subject system hints, penalty for extra title tokens and
  bundles, media type penalty when present and a small downloads tie-breaker.
  It preserves original index as the final tie-breaker.
- `ArchiveOrgProvider` becomes thread-safe (lock around cache, warnings,
  counters, truncation and cancellation flags). `search()` accepts keyword-only
  `dat_titles` and `progress` callbacks and fetches metadata in parallel with
  `ThreadPoolExecutor(max_workers=cfg.metadata_workers)` while preserving the
  selected document order. It honors cancellation, calls `progress(done,
  total)` after each fetched item, and keeps the existing warning strings.
- A reusable provider instance is stored on the runtime context so the
  metadata cache survives consecutive searches within a session.

### 4. DAT integration in `search_roms`

`search_roms(..., *, dat_store=None, progress=None)`:

- Before the provider call, load `dat_store.get_index(system)` (if provided)
  and pass up to three canonical title suggestions through the provider's
  optional `dat_titles` keyword (introspected for compatibility with custom
  providers).
- Forward `progress` to providers that accept it.
- After candidate filtering, match each candidate's IA `md5`/`sha1` against
  `DatIndex`. On a match set `candidate.dat_verified = True`,
  `candidate.dat_name = game.name`, and replace `candidate.filename` with the
  canonical single-ROM filename when one matches the same extension.
- `RomCandidate` gains optional trailing fields `dat_verified: bool = False`
  and `dat_name: str | None = None`.

### 5. Runtime wiring, duplicate detection and UI

- Runtime context holds a `DatStore` built from the configuration (or an
  injected test store). `--dry-run` passes `read_only=True`.
- The search tool handler emits progress events with a `percent` payload so
  the canvas busy bar and terminal progress line show metadata progress.
  The terminal progress formatter shows a percentage when `percent` is present
  without a total.
- `Option` gains optional `dat_verified: bool = False` and `dat_name: str = ""`;
  `make_option`, `_format_options` and the SDL/TUI selection views show a
  localized verified badge. Existing options render unchanged when the flag is
  false.
- `prepare_download` detects an already installed game in the destination
  system folder by normalized title (region/revision tags ignored, disc number
  preserved) when there is no exact filename collision, and appends
  `installed:<existing_filename>` to warnings. Canvas and terminal
  confirmations localize it with the new `warnings.installed` catalog key;
  raw tokens never leak to the user.
- New i18n keys exist in both `en.json` and `es.json` with matching named
  placeholders: `canvas.dat.badge`, `warnings.installed`.

### 6. Documentation and verification

Update README: search behavior, config defaults, DAT cache location and
attribution (libretro-database, CC-BY-SA 4.0, No-Intro/Redump), state files,
tests and the on-device verification table. Record real measurements on the
console only after running them.

## Constraints

- Python >= 3.10 and standard library only; no new runtime dependencies.
- English code, identifiers, comments, log messages and README; Spanish only
  in `i18n/es.json` and allowed docs/tests. No emojis.
- Tests must pass with the network guard enabled; inject fetchers/opener
  doubles and use fixtures under `tests/fixtures/`.
- `--version`, `--check`, `--dry-run` create no directories or files.
- All on-device writes stay under `state_dir`, using atomic temp files and
  exFAT-safe operations.
- Unknown configuration keys, wrong types and out-of-range values are
  rejected with English `config_error` messages that never include values.
- Existing public tool schemas, confirmation gate and download fallbacks keep
  working when DATs are disabled, unavailable or offline.

## Review focus

- Offline or malformed DAT fetch must never break search or create partial
  files in the cache directory.
- Parallel metadata fetching must preserve selected-document order and cancel
  promptly without leaking threads or duplicate candidates.
- Canonical renaming must only apply to verified single-ROM direct files with
  the same extension, never archives, multi-disc sets or mismatched hashes.
- Duplicate detection must not flag another disc of the same multi-disc game
  and must not fire when the exact destination filename collision already
  warns.
- Existing canvas/TUI layouts at 64x28, 60x20 and 40x12 must stay within
  width/height limits and unverified candidates must render as before.
