# ROM Search Skill

Use this workflow whenever the user asks to find or download a game or ROM.

## Resolve the target scope

- If the user already named a KNULLI system or one of its aliases, resolve its canonical `system` code (for example `snes`, `nes`, `n64`, `psx`, `segacd`, `fbneo`) and pass it to `search_roms`. Never pass a display name.
- If the user gives only a game title or asks for all consoles, call `search_roms` with `system: null` and `all_systems: true` instead of guessing a console. The tool returns up to eight candidates grouped by system (`groups` summary and per-candidate `system`); do not run parallel searches across systems for one request.
- Call `detect_system(game_name=...)` only when the user asks for automatic detection, wants a console suggestion, or you need to resolve an explicit system mention. If a title has several plausible systems and the user has not chosen one, prefer the all-consoles grouped search; ask one short question only when the user explicitly wants a single-system result and the scope is still unclear.
- If the user named a system, use that system even when a title matches another platform better; let the tools validate it.

## Require compatible files

- Only consider candidates whose `system` matches the chosen console (or a reported group in an all-consoles search) and whose `filename` extension is valid for that system.
- In an all-consoles response, use the grouped `system` values to describe where each game runs and never merge two groups into one target system.
- Never present `.exe`, `.msi`, `.bat`, `.cmd`, `.sh`, `.apk`, `.dmg` or another installer/executable as a cartridge or disc ROM for systems such as SNES, NES, N64, GBA, Genesis, PSX, Sega CD or the arcade systems.
- An `.exe` file is valid only for systems that explicitly allow it (for example Amiga or Cave Story).
- For arcade systems (`fbneo`, `mame`, `neogeo`) packed `.zip` or `.7z` files are the normal ROM format.
- `zip` and `7z` are valid containers only for systems that list them; extraction filters their contents.
- If a user-supplied URL or filename contradicts the chosen system, report the mismatch and ask for the correct system or file instead of claiming it will work.

## Choose among compatible candidates

- Prefer a direct ROM or disc file (`is_archive: false`) over an archive when both match, except for systems that keep packed files.
- Prefer individual games (`is_bundle: false`) over collections, compilations or emulator packs; never auto-select a bundle.
- Rely on the UI and tool ordering for region and revision preference unless the user asks for a specific one; do not repeat the full candidate list.
- Select candidates only by the 1-based index from `get_pending_candidates`.
- If no compatible candidate exists, say so and offer to search another system or accept a link the user owns.

## Use current network and tool state

- Treat each tool result as the current state of the network and the search.
- If `search_roms` returns `network_error`, or a warning reports a network, timeout or provider failure, relay that the search could not reach the network and suggest retrying or pasting a direct link.
- Do not retry the same failed search in a loop, invent candidates, or fall back to a wrong file or system.
- Respect `cancelled`, `unknown_system`, `invalid_arguments` and empty results; follow the returned `hint` once and stop.
