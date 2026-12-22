"""Local, deterministic system detection from game titles and hints."""

from __future__ import annotations

from typing import Mapping

from core.models import Detection
from core.systems import SystemInfo
from utils.text import normalize, tokenize

# Curated franchise and title cues for common KNULLI systems. Values are
# normalized phrases; matching is phrase-aware and accent-insensitive.
_TITLE_CUES: dict[str, tuple[str, ...]] = {
    "snes": (
        "super mario world",
        "super mario kart",
        "zelda a link to the past",
        "donkey kong country",
        "chrono trigger",
        "super metroid",
        "f zero",
        "earthbound",
        "star fox",
        "secret of mana",
        "final fantasy vi",
        "final fantasy iv",
        "mega man x",
        "super castlevania",
        "kirby super star",
        "super ghouls n ghosts",
        "contra iii",
        "street fighter ii turbo",
        "yoshis island",
    ),
    "nes": (
        "super mario bros",
        "mario bros",
        "the legend of zelda",
        "metroid",
        "contra",
        "castlevania",
        "mega man",
        "duck hunt",
        "punch out",
        "kirbys adventure",
        "final fantasy",
        "ninja gaiden",
        "double dragon",
        "battletoads",
        "excitebike",
        "ice climber",
        "kid icarus",
        "tetris",
    ),
    "n64": (
        "super mario 64",
        "ocarina of time",
        "majoras mask",
        "goldeneye",
        "mario kart 64",
        "super smash bros",
        "banjo kazooie",
        "conkers bad fur day",
        "perfect dark",
        "star fox 64",
        "paper mario",
        "donkey kong 64",
    ),
    "megadrive": (
        "sonic the hedgehog",
        "sonic 2",
        "sonic 3",
        "sonic and knuckles",
        "sonic & knuckles",
        "streets of rage",
        "golden axe",
        "phantasy star",
        "shining force",
        "gunstar heroes",
        "comix zone",
        "ecco the dolphin",
        "toejam and earl",
        "ranger x",
        "beyond oasis",
        "kid chameleon",
        "altered beast",
        "columns",
    ),
    "segacd": (
        "sonic cd",
        "lunar the silver star",
        "lunar eternal blue",
        "snatcher",
        "shining force cd",
        "popful mail",
        "silpheed",
        "vay",
        "dark wizard",
        "keio flying squadron",
        "earthworm jim special edition",
        "final fight cd",
    ),
    "psx": (
        "metal gear solid",
        "final fantasy vii",
        "final fantasy viii",
        "final fantasy ix",
        "final fantasy tactics",
        "resident evil",
        "silent hill",
        "crash bandicoot",
        "spyro the dragon",
        "gran turismo",
        "tekken",
        "castlevania symphony of the night",
        "chrono cross",
        "vagrant story",
        "parasite eve",
        "tomb raider",
        "crash team racing",
        "final fantasy origins",
        "legend of mana",
        "xenogears",
        "suikoden",
        "wild arms",
        "breath of fire",
        "dino crisis",
        "medievil",
        "ape escape",
        "ridge racer",
        "wip3out",
    ),
    "saturn": (
        "nights into dreams",
        "panzer dragoon",
        "shining force iii",
        "guardian heroes",
        "virtua fighter",
        "sega rally",
        "burning rangers",
        "dragon force",
        "radiant silvergun",
        "x men vs street fighter",
        "marvel super heroes",
        "sega ages",
    ),
    "dreamcast": (
        "sonic adventure",
        "shenmue",
        "jet set radio",
        "skies of arcadia",
        "power stone",
        "soulcalibur",
        "crazy taxi",
        "resident evil code veronica",
        "marvel vs capcom 2",
        "grandia ii",
        "phantasy star online",
        "space channel 5",
        "chu chu rocket",
        "sega bass fishing",
        "virtua tennis",
        "house of the dead",
        "alone in the dark",
    ),
    "gba": (
        "pokemon ruby",
        "pokemon sapphire",
        "pokemon emerald",
        "pokemon fire red",
        "pokemon leaf green",
        "mario kart super circuit",
        "metroid fusion",
        "metroid zero mission",
        "golden sun",
        "advance wars",
        "fire emblem",
        "castlevania aria of sorrow",
        "the legend of zelda the minish cap",
        "super mario advance",
        "mario and luigi superstar saga",
        "final fantasy tactics advance",
        "mother 3",
        "wario land 4",
    ),
    "gb": (
        "super mario land",
        "tetris",
        "links awakening",
        "pokemon red",
        "pokemon blue",
        "pokemon yellow",
        "wario land",
        "kirbys dream land",
        "metroid ii",
        "final fantasy adventure",
        "donkey kong land",
        "battle arena toshinden",
    ),
    "gbc": (
        "pokemon crystal",
        "pokemon gold",
        "pokemon silver",
        "zelda oracle of ages",
        "zelda oracle of seasons",
        "wario land 3",
        "survival kids",
        "shantae",
    ),
    "nds": (
        "pokemon diamond",
        "pokemon pearl",
        "pokemon platinum",
        "pokemon heartgold",
        "pokemon soulsilver",
        "pokemon black",
        "pokemon white",
        "mario kart ds",
        "new super mario bros",
        "the legend of zelda phantom hourglass",
        "animal crossing wild world",
        "brain age",
        "castlevania dawn of sorrow",
        "final fantasy iv",
        "professor layton",
    ),
    "mastersystem": (
        "alex kidd in miracle world",
        "alex kidd the lost stars",
        "wonder boy iii the dragons trap",
    ),
    "psp": (
        "god of war chains of olympus",
        "crisis core",
        "crisis core final fantasy vii",
        "monster hunter freedom",
        "lumines",
        "ridge racer",
        "persona 3 portable",
        "daxter",
        "patapon",
        "locoroco",
        "metal gear solid peace walker",
        "final fantasy vii crisis core",
        "grand theft auto liberty city stories",
    ),
    "ps2": (
        "shadow of the colossus",
        "god of war",
        "metal gear solid 2",
        "metal gear solid 3",
        "final fantasy x",
        "final fantasy xii",
        "gran turismo 3",
        "gran turismo 4",
        "grand theft auto san andreas",
        "ico",
        "kingdom hearts",
        "devil may cry",
        "onimusha",
        "ratchet and clank",
        "jak and daxter",
        "silent hill 2",
        "resident evil 4",
        "persona 4",
        "disgaea",
    ),
    "gamecube": (
        "super smash bros melee",
        "super mario sunshine",
        "the legend of zelda the wind waker",
        "metroid prime",
        "resident evil 4",
        "animal crossing",
        "mario kart double dash",
        "pikmin",
        "luigis mansion",
        "fire emblem path of radiance",
        "paper mario the thousand year door",
        "f zero gx",
    ),
    "neogeo": (
        "metal slug",
        "the king of fighters",
        "king of fighters",
        "fatal fury",
        "samurai shodown",
        "samurai spirits",
        "art of fighting",
        "world heroes",
        "windjammers",
        "garou mark of the wolves",
        "last blade",
        "pulstar",
        "blazing star",
        "neo turf masters",
        "baseball stars",
        "magician lord",
    ),
    "fbneo": (
        "street fighter ii",
        "street fighter alpha",
        "marvel vs capcom",
        "x men vs street fighter",
        "dungeons and dragons",
        "cadillacs and dinosaurs",
        "final fight",
        "aliens vs predator",
        "armed police batrider",
        "battle garegga",
        "donpachi",
        "dodonpachi",
        "esp rade",
        "ketsui",
        "progear",
        "mushihimesama",
        "raiden",
        "galaga",
        "pac man",
        "donkey kong",
        "frogger",
        "dig dug",
        "bubble bobble",
        "double dragon",
        "golden axe",
        "contra",
        "ghosts n goblins",
        "1942",
        "1943",
        "commando",
        "mercs",
        "strider",
    ),
    "mame": (
        "street fighter ii",
        "pac man",
        "galaga",
        "donkey kong",
        "frogger",
        "dig dug",
        "bubble bobble",
        "double dragon",
        "contra",
        "ghosts n goblins",
        "out run",
        "after burner",
        "space harrier",
        "hang on",
        "galaxy force",
        "virtua racing",
        "daytona usa",
        "sega rally",
        "ridge racer",
        "tekken",
        "dance dance revolution",
        "time crisis",
        "house of the dead",
    ),
    "saturn": (
        "nights into dreams",
        "panzer dragoon",
        "shining force iii",
        "guardian heroes",
        "virtua fighter",
        "sega rally",
        "burning rangers",
        "dragon force",
        "radiant silvergun",
    ),
    "atari2600": (
        "adventure",
        "combat",
        "pitfall",
        "river raid",
        "space invaders",
        "asteroids",
        "missile command",
        "centipede",
        "yars revenge",
        "breakout",
        "pong",
    ),
    "c64": (
        "maniac mansion",
        "the last ninja",
        "impossible mission",
        "bubble bobble",
        "elite",
        "turrican",
        "mayhem in monsterland",
        "monty on the run",
    ),
    "amiga": (
        "turrican",
        "shadow of the beast",
        "lemmings",
        "speedball 2",
        "sensible soccer",
        "cannon fodder",
        "syndicate",
        "another world",
        "flashback",
        "monkey island",
        "the secret of monkey island",
    ),
    "pcengine": (
        "bonk",
        "castlevania rondo of blood",
        "ys book i ii",
        "blazing lazers",
        "soldier blade",
        "gate of thunder",
        "bomberman",
        "parasol stars",
    ),
    "neogeocd": (
        "metal slug",
        "king of fighters",
        "samurai shodown",
        "fatal fury",
        "art of fighting",
        "pulstar",
        "last blade",
        "viewpoint",
        "windjammers",
    ),
    "wonderswan": (
        "final fantasy",
        "digimon",
        "gunpey",
        "judgement silversword",
        "klonoa",
        "mega man",
        "rockman",
        "runelords",
    ),
    "virtualboy": (
        "virtual boy wario land",
        "red alarm",
        "mario tennis",
        "teleroboxer",
        "jack bros",
        "galactic pinball",
    ),
    "sega32x": (
        "knuckles chaotix",
        "virtua racing",
        "star wars arcade",
        "doom",
        "after burner complete",
        "space harrier complete",
        "kolibri",
        "tempo",
    ),
    "segagamegear": (
        "sonic the hedgehog",
        "sonic 2",
        "shining force",
        "phantasy star",
        "streets of rage",
        "columns",
        "castle of illusion",
        "land of illusion",
        "defenders of oasis",
        "gunstar heroes",
    ),
    "gamegear": (
        "shining force",
        "phantasy star",
        "streets of rage",
        "columns",
        "castle of illusion",
        "land of illusion",
        "defenders of oasis",
        "gunstar heroes",
    ),
    "atarilynx": (
        "blue lightning",
        "california games",
        "chip s challenge",
        "gauntlet",
        "klax",
        "paperboy",
        "rampart",
        "rygar",
        "shadow of the beast",
        "todd s adventures in slime world",
        "zarlor mercenary",
    ),
    "lynx": (
        "blue lightning",
        "california games",
        "chip s challenge",
        "gauntlet",
        "klax",
        "paperboy",
        "rampart",
        "rygar",
        "shadow of the beast",
    ),
    "ngp": (
        "metal slug",
        "king of fighters",
        "samurai shodown",
        "fatal fury",
        "sonic the hedgehog",
        "snk vs capcom",
        "biomotor unitron",
        "card fighters clash",
    ),
    "neogeopocket": (
        "metal slug",
        "king of fighters",
        "samurai shodown",
        "fatal fury",
        "snk vs capcom",
        "biomotor unitron",
        "card fighters clash",
    ),
    "wii": (
        "super mario galaxy",
        "the legend of zelda twilight princess",
        "wii sports",
        "mario kart wii",
        "super smash bros brawl",
        "metroid prime 3",
        "new super mario bros wii",
        "xenoblade chronicles",
    ),
    "gc": (
        "super smash bros melee",
        "super mario sunshine",
        "the legend of zelda the wind waker",
        "metroid prime",
        "mario kart double dash",
        "pikmin",
    ),
    "dreamcast": (
        "sonic adventure",
        "shenmue",
        "jet set radio",
        "skies of arcadia",
        "power stone",
        "soulcalibur",
        "crazy taxi",
        "marvel vs capcom 2",
    ),
}


def _system_aliases(name: str, info: SystemInfo) -> list[str]:
    aliases = [name, info.name]
    aliases.extend(info.aliases)
    normalized: list[str] = []
    seen: set[str] = set()
    for alias in aliases:
        text = normalize(alias)
        if text and text not in seen:
            seen.add(text)
            normalized.append(text)
    return normalized


def _alias_matches(title: str, title_tokens: set[str], alias: str) -> bool:
    alias_tokens = tokenize(alias)
    if not alias_tokens:
        return False
    if len(alias_tokens) == 1:
        token = alias_tokens[0]
        if len(token) <= 2:
            return token in title_tokens
        return token in title_tokens or token in title.replace(" ", "")
    alias_phrase = " ".join(alias_tokens)
    return alias_phrase in title


def _contains_phrase(sequence: list[str], phrase: list[str]) -> bool:
    if not phrase or len(phrase) > len(sequence):
        return False
    width = len(phrase)
    return any(
        sequence[index : index + width] == phrase
        for index in range(len(sequence) - width + 1)
    )


def _cue_score(title: str, title_tokens: set[str], cues: tuple[str, ...]) -> float:
    title_sequence = tokenize(title)
    best = 0.0
    for cue in cues:
        cue_tokens = tokenize(cue)
        if not cue_tokens:
            continue
        count = len(cue_tokens)
        if _contains_phrase(title_sequence, cue_tokens):
            score = min(0.94, 0.66 + 0.055 * count)
        elif all(tok in title_tokens for tok in cue_tokens):
            score = min(0.90, 0.58 + 0.045 * count)
        else:
            continue
        best = max(best, score)
    return best


def detect_system(
    game_name: str,
    systems: Mapping[str, SystemInfo],
    hint: str | None = None,
) -> Detection:
    """Detect a KNULLI system from a title using local rules and optional hint."""
    if not isinstance(game_name, str) or not game_name.strip():
        return Detection(system=None, confidence=0.0, alternatives=[])
    title = normalize(game_name)
    title_tokens = set(tokenize(game_name))
    if not title_tokens:
        return Detection(system=None, confidence=0.0, alternatives=[])
    scores: dict[str, float] = {}
    # Direct system aliases mentioned in the title.
    for name, info in systems.items():
        aliases = _system_aliases(name, info)
        best_alias = 0.0
        for alias in aliases:
            if _alias_matches(title, title_tokens, alias):
                token_count = len(tokenize(alias))
                best_alias = max(best_alias, 0.94 if token_count > 1 else 0.9)
        cue = _cue_score(title, title_tokens, _TITLE_CUES.get(name, ()))
        value = max(best_alias, cue)
        if value > 0:
            scores[name] = value
    # Cues for systems that may use alternate directory names.
    for cue_system, cues in _TITLE_CUES.items():
        if cue_system not in systems:
            continue
        cue = _cue_score(title, title_tokens, cues)
        if cue > scores.get(cue_system, 0.0):
            scores[cue_system] = cue
    hint_system: str | None = None
    if isinstance(hint, str) and hint.strip():
        hint_text = normalize(hint)
        hint_tokens = set(tokenize(hint))
        best_hint = 0.0
        for name, info in systems.items():
            for alias in _system_aliases(name, info):
                if _alias_matches(hint_text, hint_tokens, alias):
                    if 0.98 > best_hint:
                        hint_system = name
                        best_hint = 0.98
            cue = _cue_score(hint_text, hint_tokens, _TITLE_CUES.get(name, ()))
            if cue > best_hint:
                hint_system = name
                best_hint = cue
        if hint_system is not None:
            scores[hint_system] = min(0.99, scores.get(hint_system, 0.0) + 0.38)
            if scores[hint_system] == 0.38:
                scores[hint_system] = 0.62
    if not scores:
        return Detection(system=None, confidence=0.0, alternatives=[])
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    top_system, top_score = ordered[0]
    # If multiple systems match the same cue, reduce confidence.
    if len(ordered) > 1 and ordered[1][1] == top_score and hint_system != top_system:
        confidence = round(min(top_score * 0.5, 0.49), 4)
    else:
        confidence = round(min(top_score, 0.99), 4)
        if len(ordered) > 1 and ordered[1][1] >= top_score - 0.02 and hint_system != top_system:
            confidence = round(min(confidence * 0.65, 0.59), 4)
    alternatives = [
        {"system": name, "confidence": round(min(score, 0.99), 4)}
        for name, score in ordered[1:]
        if score > 0
    ]
    return Detection(system=top_system, confidence=confidence, alternatives=alternatives)
