# All-consoles search and grouped results design

Date: 2026-12-21
Status: implemented

## Problem

`Auto (detect from title)` resolves a title to one system, so an
unqualified search such as `commando` chose FBNeo and showed only its five
arcade candidates. The selector's `All systems...` entry was only a catalog
submenu; no mode searched across consoles. The backend accepted
`system=None`, but it stratified nothing, probed one global top-eight
metadata batch and used title-only detection that could assign the same
franchise cue to every platform. Generic alias markers (`nes` inside
`snes`, `final`/`advance`/`color`) also produced cross-platform leaks.

## Gap analysis

Four parallel investigations covered backend classification, SDL/TUI
interaction, current ROM-manager practice and repository integration.

- **Search backend:** one broad Internet Archive query was correct for
  latency, but metadata selection needed per-platform distribution and
  classification needed positive evidence instead of title guesses. The
  live `emulator` and `emulator_ext` fields are reliable for most software
  items, collections are useful but not a complete taxonomy, and the
  ten-console matrix relies on the existing extension/marker contract.
- **UI/UX:** SDL needs an explicit scope distinct from Auto, grouped cards
  without consuming the five-card viewport, preserved download indices and
  confirmation-back focus. TUI can render non-selectable group headers as
  long as the selected row remains visible at 64x28, 60x20 and 40x12.
  Single-system results should keep the existing layout.
- **State of the art:** Batocera/KNULLI quick search, RomM, RetroArch and
  ES-DE all expose global search or cross-system collections with the
  platform visible per row/group; none silently auto-pick a console for an
  unqualified query. Round-robin quotas within the existing eight-result cap
  avoid platform dominance while keeping request and UI budgets bounded.
- **Integration:** `ui.max_results` stays 1..8 with no new config keys so
  existing devices keep working after upgrade. New behavior lives in the
  tool contract (`all_systems`), the scope label and grouped rendering.

## Decisions

- Default scope is **All consoles**; **Auto (detect from title)** is the
  second selector item and keeps its previous single-system behavior.
  Manual systems override the global scope. The catalog item is renamed
  **Browse all systems...** and uses a separate `catalog` mode.
- Pasting a URL always resolves a concrete system before confirmation.
- The all-console search returns at most `ui.max_results` (eight)
  candidates. Raw matches are ordered by score, groups by best match, and
  quota slots are assigned round-robin; surplus slots return to groups with
  more matches. Flat candidate order is group-contiguous so 1-based download
  indices remain stable.
- Platform evidence priority is curated metadata/emulator markers from
  `collection`, `subject`, `title`, `identifier`, `emulator` and metadata
  filename/format, followed by an unambiguous extension. Ambiguous
  containers with no evidence are excluded from all-console results.
  Explicit-system searches still accept untagged ambiguous files when there
  is no evidence of a conflicting platform.
- `SearchResult.groups` carries `SearchGroup(system, candidates,
  total_found)`. Tool responses include per-candidate `system` and a compact
  `groups` summary. Per-system DAT indexes are looked up lazily only for
  candidate systems in all-console mode.
- SDL renders a sticky console rail in the subtitle band and prefixes card
  meta with the console short name when more than one group is present.
  TUI inserts bold `SYSTEM (count)` header rows and drops them for a single
  group. Selection index spans candidates only.

## Verification

- `tests/test_all_consoles_search.py`: marker regressions, specials PC/
  Android/NES leak rejection, live-shaped all-console classification and
  groups, stratified preselection, round-robin quotas and region filtering,
  per-system DAT lookup, tool schema boolean validation.
- `tests/test_sdl_ui.py` and `tests/test_ui.py`: scope state, dropdown modes,
  grouped rail/headers, compact geometry, all/auto/manual/URL flows.
- `tests/test_search_matrix.py` and existing search/DAT/tool/UI suites stay
  green. A live Internet Archive `commando` all-console query returned eight
  candidates across seven systems with no PC/Android/NES false positives.
