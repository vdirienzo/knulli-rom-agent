"""Policy tests for language, emoji, i18n, imports and retired features.

The scanner helpers in this module return lists of human-readable violation
strings so they can be exercised with synthetic negative fixtures built at
runtime. The workspace tests at the bottom call the same helpers on the real
project files.
"""

from __future__ import annotations

import ast
import io
import json
import re
import string
import sys
import tokenize
from pathlib import Path
from typing import Any, Iterable, Iterator

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".superpowers",
        "vendor",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "venv",
        "node_modules",
    }
)

BINARY_EXTENSIONS = frozenset(
    {
        ".pyc",
        ".pyo",
        ".whl",
        ".zip",
        ".7z",
        ".rar",
        ".gz",
        ".bz2",
        ".xz",
        ".tar",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".webp",
        ".bmp",
        ".pdf",
        ".so",
        ".dll",
        ".dylib",
        ".o",
        ".a",
        ".bin",
        ".rom",
        ".exe",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".flac",
        ".part",
    }
)

# Explicit emoji, pictograph, keycap and variation-selector ranges.
EMOJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x1F000, 0x1FAFF),
    (0x1F1E6, 0x1F1FF),
    (0x2600, 0x26FF),
    (0x2700, 0x27BF),
    (0x231A, 0x231B),
    (0x23E9, 0x23F3),
    (0x23F8, 0x23FA),
    (0x25FD, 0x25FE),
    (0x2B1B, 0x2B1C),
    (0x2B50, 0x2B50),
    (0x2B55, 0x2B55),
    (0x3030, 0x3030),
    (0x303D, 0x303D),
    (0x3297, 0x3297),
    (0x3299, 0x3299),
    (0xFE0F, 0xFE0F),
    (0x20E3, 0x20E3),
    (0xE0020, 0xE007F),
)
EMOJI_RE = re.compile(
    "[" + "".join(f"\\U{start:08X}-\\U{end:08X}" for start, end in EMOJI_RANGES) + "]"
)

# Spanish words are stored reversed so this policy module itself does not
# contain Spanish literals in its own source strings. Accented forms are
# caught by the accent check below, so the word lists only need unaccented
# spellings. The lists focus on unambiguous Spanish words and verb forms.
_SPANISH_STRONG_REVERSED = (
    "ojaba otreiba odneirba rirba aca noicca senoicca sotneca odatpeca ratpeca odavitca "
    "noicazilautca sameda aicnetrevda saicnetrevda ragerga iha aroha aznacla atrela ogla "
    "neiugla alla illa radna seroiretna noicacilpa raterpa iuqa ovihcra sovihcra "
    "otnemugra sotnemugra racnarra olgerra abirra noicubirta euqnua etnesua rotua osiva "
    "sosiva aduya emaduya raduya emajab rajab arednab arrab odaeuqolb oeuqolb odarrob "
    "rarrob notob senotob aneub oneub acsub emacsub odnacsub racsub adeuqsub sadeuqsub "
    "anedac sanedac raibmac noicalecnac odalecnac odnalecnac ralecnac otadidnac "
    "sotadidnac odagrac odnagrac ragrac ateprac sateprac osac sosac adlec sadlec odarrec "
    "odnarrec rarrec evalc sevalc etneilc setneilc ogidoc noisiloc odnamoc sodnamoc "
    "raznemoc sallimoc odatelpmoc rednerpmoc raborpmoc arodatupmoc noixenoc senoixenoc "
    "noicarugifnoc senoicarugifnoc odarugifnoc noicamrifnoc odamrifnoc odnamrifnoc "
    "ramrifnoc reconoc odiconoc alosnoc salosnoc ematnoc ratnoc raunitnoc aipoc raipoc "
    "saipoc setehcroc noiccerroc otpurroc ratroc odaerc raerc ordauc anetnerauc emiced "
    "somiced riced odnajed rajed ahcered sohcered odavitcased ollorrased agracsed "
    "odagracsed emagracsed odnagracsed ragracsed sagracsed odiconocsed edsed "
    "odatilibahsed recahsed ralatsnised elbagelpsed seupsed onitsed reneted odineted "
    "odneineted necid sotigid ogid ejid noiccerid oirotcerid soirotcerid elbinopsid "
    "ovitisopsid sovitisopsid odacilpud sodacilpud ratide odnatuceje ratuceje olpmeje "
    "solpmeje noiccele odigele rigele odanimile ranimile razepme rodalume serodalume "
    "odartnocne rartnocne odacofne rednetne secnotne adartne rartne ertne sere "
    "odneibircse ribircse otircse rahcucse oicapse soicapse arepse odnarepse ameuqse "
    "sodatse somatse natse yotse otneve sotneve otixe rallaf ollaf sollaf atlaf natlaf "
    "etnatlaf ahcef sahcef etajif odazilanif otamrof euf etneuf iuf noicnuf ranoicnuf "
    "senoicnuf opurg odadraug odnadraug radraug noiug odatilibah ralbah ecah somecah "
    "necah recah secah aicah ogah atsah ohceh atneimarreh satneimarreh ecih lairotsih "
    "saroh amoidi samoidi ovitcani noicamrofni odaicini odnaicini raicini oicini "
    "noicalatsni odalatsni rodalatsni emalatsni odnalatsni ralatsni aicnatsni "
    "etneicifusni ratnetni otnetni sotnetni odilavni adreiuqzi samaj ogeuj sogeuj odiel "
    "artel sartel odneyel aicnecil etimil setimil odnaipmil raipmil aenil saenil odatsil "
    "otsil sevall ragell ogeul alam olam odnam apam aniuqam omixam somixam salucsuyam "
    "rojem airomem ejasnem sejasnem sesem odotem sodotem sartneim sodnugesilim ominim "
    "sominim salucsunim sotunim rarim oledom soledom emartsom odnartsom rartsom odivom "
    "ahcum sahcum ohcum sohcum eidan oirasecen ratisecen serbmon aveun oveun oremun "
    "soremun acnun otejbo sotejbo oirotagilbo ratluco odapuco oditimo noicpo lanoicpo "
    "senoicpo rodanedro siap sesiap arbalap sarbalap allatnap sallatnap ortemarap "
    "sortemarap rarap laicrap selaicrap sisetnerap ofarrap ridep odnagep ragep roep "
    "aneuqep oneuqep odidrep osimrep sosimrep oditimrep ritimrep noicitep senoicitep acop "
    "sacop ocop socop somedop redop sedop renop euqrop ireferp ojiferp atnugerp ratnugerp "
    "satnugerp ranoiserp aremirp oremirp odnaborp raborp amelborp noiccudorp amargorp "
    "osergorp odibihorp otceyorp abeurp sabeurp edup edeup nedeup odeup sotreup "
    "noicautnup somereuq rereuq sereuq ereiuq nereiuq oreiuq esiuq ratiuq ziar odazahcer "
    "razahcer senoiger recaher odnatnetnier otnetnier sotnetnier joler odarbmoner "
    "oirotisoper odireuqer odatlaser avreser odlapser atseupser satseupser odaruatser "
    "raruatser odatluser sodatluser rasiver atur satur ebas somebas nebas sebas racas "
    "adilas odneilas rilas riuges nuges adnuges sodnuges noicceles odanoicceles "
    "odnanoicceles ranoicceles senoicceles sanames aires rodivres serodivres erpmeis "
    "songis etneiugis setneiugis olobmis solobmis ametsis sametsis erbos ribircserbos "
    "otircserbos duticilos seduticilos noiculos somos odatropos atepracbus ribus "
    "etneicifus ojifus onamat neibmat ocopmat alcet odalcet sodalcet salcet selaropmet "
    "somenet renet senet ognet arecret orecret odanimret ranimret otxet sotxet opmeit "
    "eneit neneit sopit racot odnajabart noiccudart evut amitlu omitlu acinu ocinu rasu "
    "oirausu soirausu razilitu odilav serolav somav ev somev nev ognev rinev anatnev "
    "sanatnev oev noicacifirev odnacifirev racifirev sev ajeiv ojeiv eneiv revlov yov"
)
_SPANISH_WEAK_REVERSED = (
    "la anugla sanugla onugla sonugla roiretna leuqa alleuqa salleuqa solleuqa etnatsab "
    "adac opmac acihc anmuloc sanmuloc lauc selauc odnauc otad sotad led ednod le salle "
    "solle ase sase ese ose sose atse satse etse otse sotse alif salif al sal atsil "
    "satsil sol amsim omsim datim yum adan nugnin anugnin onugnin sartoson sortoson arto "
    "sarto orto sorto arap etrap orep rop otreup seup otnup sotnup euq neiuq seneiuq "
    "rednopser rebas odnuges ares albat salbat lat adot sadot odot sodot nu anu sanu sonu "
    "sedetsu zev"
)
_SPANISH_PHRASES_REVERSED = (
    "rovaf rop|ograbme nis|odreuca ed|dadilaer ne|euq yah|euq eneit|res edeup|euq ol|le euq|"
    "al euq|al ed|sol ed|sal ed|nu ed|anu ed|le ne|al ne|sol ne|sal ne|le noc|al noc|sol noc|"
    "sal noc|nu se|anu se|sol nos|sal nos|es on|on is|aes o|on euqnua|otnat sartneim|oveun ed|"
    "aroha rop|adud nis|oibmac ne|sonem la|secev a|odnauc ne zev ed|olpmeje rop|lareneg ne|"
    "latot ne|atleuv ed|onam a|odnof a|odnof ed|etnerf ne|etnerf ed|lanif la|nif ne|nif rop|"
    "nif nis|osap ed|oires ne|dadrev ed|dadrev al|sonem ol rop|opmeit omsim la|"
    "arenam anugla ed|arenam arto ed|alosnoc al ne|ametsis le|alosnoc al"
)
_IDENTIFIER_EXTRA_REVERSED = (
    "roiretna opmac sopmac anmuloc sanmuloc emad otad sotad ecid alif salif reel atsil "
    "satsil revom otreup otnup sotnup rednopser rebas odnuges ares yos albat salbat rolav"
)


def _decode_reversed_words(raw: str) -> frozenset[str]:
    return frozenset(word[::-1] for word in raw.split() if word)


def _decode_reversed_phrases(raw: str) -> tuple[str, ...]:
    return tuple(phrase[::-1] for phrase in raw.split("|") if phrase)


SPANISH_STRONG = _decode_reversed_words(_SPANISH_STRONG_REVERSED)
SPANISH_WEAK = _decode_reversed_words(_SPANISH_WEAK_REVERSED)
SPANISH_PHRASES = _decode_reversed_phrases(_SPANISH_PHRASES_REVERSED)
IDENTIFIER_EXTRA_SPANISH = _decode_reversed_words(_IDENTIFIER_EXTRA_REVERSED)

SPANISH_ACCENT_CHARS = frozenset("áéíóúüñÁÉÍÓÚÜÑ¿¡")
# A word is a maximal letter run not adjacent to another word character
# (letters, digits or underscore). This avoids splitting hexadecimal hashes.
WORD_RE = re.compile(r"(?<!\w)[^\W\d_]+(?!\w)", re.UNICODE)

ENGLISH_CONFIRM_SAFE = frozenset(
    {
        "yes",
        "no",
        "y",
        "n",
        "s",
        "cancel",
        "ok",
        "okay",
        "sure",
        "confirm",
        "continue",
        "proceed",
        "true",
        "false",
    }
)

STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__"}
LOCAL_APP_MODULES = frozenset({"core", "tools", "ui", "utils", "i18n", "agent", "main"})
LOCAL_TEST_MODULES = LOCAL_APP_MODULES | frozenset({"tests", "scripts", "conftest"})
IMPORT_WHITELIST: dict[str, frozenset[str]] = {
    "app": STDLIB_MODULES | {"rich"} | LOCAL_APP_MODULES,
    "script": STDLIB_MODULES,
    "tests": STDLIB_MODULES | {"pytest", "yaml"} | LOCAL_TEST_MODULES,
    "tools/gen_font.py": (
        STDLIB_MODULES | {"rich", "PIL"} | LOCAL_APP_MODULES
    ),
}

ALLOWED_SPANISH_FILES = frozenset(
    {
        "PROMPT.md",
        "plan.md",
        "plan-gap-analysis.md",
        "data/lexicon/es.txt",
        "data/lexicon/es.bigrams",
        "data/dict/es.txt",
        "data/keywords.json",
        "data/commands.json",
        "data/systems.json",
    }
)


def is_spanish_allowed(relative_path: str) -> bool:
    """Return whether Spanish text is allowed in this workspace path."""
    rel = relative_path.replace("\\", "/").lstrip("./")
    if rel in ALLOWED_SPANISH_FILES:
        return True
    if rel.startswith("i18n/") and rel.endswith(".json"):
        name = rel[len("i18n/") :]
        if "/" not in name and name != "en.json":
            return True
    if rel.startswith("docs/"):
        return True
    if rel.startswith("scripts/fixtures/") or rel.startswith("tests/fixtures/"):
        return True
    if rel.startswith("data/lexicon/es."):
        return True
    return False


def find_emojis(text: str, *, filename: str = "<text>") -> list[str]:
    """Return violation messages for emoji or pictographic characters."""
    violations: list[str] = []
    for match in EMOJI_RE.finditer(text):
        char = match.group(0)
        line = text.count("\n", 0, match.start()) + 1
        last_newline = text.rfind("\n", 0, match.start())
        column = match.start() - last_newline
        violations.append(
            f"{filename}:{line}:{column}: emoji or pictographic symbol U+{ord(char):04X}"
        )
    return violations


def _is_ascii_letter(char: str) -> bool:
    return len(char) == 1 and ("a" <= char.lower() <= "z")


def _spanish_accent_marker(text: str) -> str | None:
    """Return an accent character used in prose, ignoring character tables."""
    has_ascii_letter = any(_is_ascii_letter(char) for char in text)
    for index, char in enumerate(text):
        if char not in SPANISH_ACCENT_CHARS:
            continue
        if char in "¿¡":
            if has_ascii_letter:
                return char
            continue
        previous = text[index - 1] if index > 0 else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        if _is_ascii_letter(previous) or _is_ascii_letter(following):
            return char
    return None


def spanish_markers(text: str, *, for_identifier: bool = False) -> list[str]:
    """Return reasons that text looks Spanish, or an empty list."""
    reasons: list[str] = []
    accent = _spanish_accent_marker(text)
    if accent:
        reasons.append(f"Spanish accented character {accent!r}")
    token_text = text.replace("_", " ") if for_identifier else text
    words = {word.lower() for word in WORD_RE.findall(token_text)}
    strong_hits = sorted(words & SPANISH_STRONG)
    if for_identifier:
        strong_hits = sorted(set(strong_hits) | (words & IDENTIFIER_EXTRA_SPANISH))
    if strong_hits:
        reasons.append("Spanish word(s): " + ", ".join(strong_hits))
    weak_hits = sorted(words & SPANISH_WEAK)
    if len(weak_hits) >= 2:
        reasons.append("Spanish function words: " + ", ".join(weak_hits))
    lowered = text.lower()
    phrase_hits = [
        phrase
        for phrase in SPANISH_PHRASES
        if re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", lowered)
    ]
    if phrase_hits:
        reasons.append("Spanish phrase: " + phrase_hits[0])
    return reasons


def _read_text(path: Path) -> str | None:
    data = path.read_bytes()
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def iter_workspace_files(root: Path = PROJECT_ROOT) -> Iterator[tuple[Path, Path]]:
    """Yield text-like workspace files with paths relative to root."""
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        yield path, rel


def load_command_tokens(root: Path = PROJECT_ROOT) -> set[str]:
    """Load Spanish slash command names and aliases from data/commands.json."""
    path = root / "data" / "commands.json"
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return set()
    tokens: set[str] = set()
    for value in _walk_json_strings(data):
        token = value.strip()
        if len(token) > 1 and token.startswith("/"):
            if spanish_markers(token[1:], for_identifier=True):
                tokens.add(token)
    return tokens


def load_confirm_tokens(root: Path = PROJECT_ROOT) -> set[str]:
    """Load Spanish confirmation words from data/keywords.json."""
    path = root / "data" / "keywords.json"
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return set()
    raw: list[str] = []
    if isinstance(data, dict):
        for key in ("confirm_yes", "confirm_no"):
            if key not in data:
                continue
            value = data[key]
            if isinstance(value, dict):
                selected: list[str] = []
                for lang in ("es", "spanish"):
                    if lang in value:
                        selected.extend(_walk_json_strings(value[lang]))
                if not selected:
                    selected = list(_walk_json_strings(value))
                raw.extend(selected)
            else:
                raw.extend(_walk_json_strings(value))
    tokens: set[str] = set()
    for value in raw:
        token = value.strip()
        if not token:
            continue
        if token.lower() in ENGLISH_CONFIRM_SAFE:
            continue
        if len(token) == 1 and token.isascii():
            continue
        tokens.add(token)
    return tokens


def _walk_json_strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _walk_json_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_json_strings(value)


def _token_pattern(token: str, *, command: bool) -> re.Pattern[str]:
    if command or token.startswith("/"):
        return re.compile(
            r"(?<![\w/])" + re.escape(token) + r"(?![\w-])", re.IGNORECASE
        )
    flags = 0 if len(token) <= 2 and token.isascii() else re.IGNORECASE
    return re.compile(r"(?<!\w)" + re.escape(token) + r"(?!\w)", flags)


def hardcoded_token_violations(
    text: str,
    *,
    filename: str,
    lineno: int,
    context: str,
    forbidden_commands: Iterable[str] = (),
    forbidden_confirm: Iterable[str] = (),
) -> list[str]:
    """Find forbidden command or confirmation tokens in one text fragment."""
    violations: list[str] = []
    for token in sorted(set(forbidden_commands)):
        if token and _token_pattern(token, command=True).search(text):
            violations.append(
                f"{filename}:{lineno}: hardcoded Spanish command token in {context}: {token!r}"
            )
    for token in sorted(set(forbidden_confirm)):
        if token and _token_pattern(token, command=False).search(text):
            violations.append(
                f"{filename}:{lineno}: hardcoded Spanish confirmation token in {context}: {token!r}"
            )
    return violations


def check_python_source(
    source: str,
    *,
    filename: str = "<string>",
    is_test: bool = False,
    forbidden_commands: Iterable[str] = (),
    forbidden_confirm: Iterable[str] = (),
) -> list[str]:
    """Check comments, docstrings, identifiers and string literals in Python."""
    violations: list[str] = []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno}: syntax error: {exc.msg}"]

    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                constant = node.body[0].value
                docstring_nodes.add(id(constant))
                reasons = spanish_markers(constant.value)
                if reasons:
                    violations.append(
                        f"{filename}:{constant.lineno}: docstring: {'; '.join(reasons)}"
                    )
                violations.extend(
                    hardcoded_token_violations(
                        constant.value,
                        filename=filename,
                        lineno=constant.lineno,
                        context="docstring",
                        forbidden_commands=forbidden_commands,
                        forbidden_confirm=forbidden_confirm,
                    )
                )

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstring_nodes
        ):
            if not is_test:
                reasons = spanish_markers(node.value)
                if reasons:
                    violations.append(
                        f"{filename}:{node.lineno}: string literal: {'; '.join(reasons)}"
                    )
            violations.extend(
                hardcoded_token_violations(
                    node.value,
                    filename=filename,
                    lineno=node.lineno,
                    context="string literal",
                    forbidden_commands=forbidden_commands,
                    forbidden_confirm=forbidden_confirm,
                )
            )

    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT:
                reasons = spanish_markers(token.string)
                if reasons:
                    violations.append(
                        f"{filename}:{token.start[0]}: comment: {'; '.join(reasons)}"
                    )
                violations.extend(
                    hardcoded_token_violations(
                        token.string,
                        filename=filename,
                        lineno=token.start[0],
                        context="comment",
                        forbidden_commands=forbidden_commands,
                        forbidden_confirm=forbidden_confirm,
                    )
                )
    except (tokenize.TokenError, IndentationError) as exc:
        violations.append(f"{filename}: tokenization error: {exc}")

    identifiers: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            identifiers.append((node.id, node.lineno, "identifier"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            identifiers.append((node.name, node.lineno, "identifier"))
        elif isinstance(node, ast.arg):
            identifiers.append((node.arg, node.lineno, "parameter"))
        elif isinstance(node, ast.Attribute):
            identifiers.append((node.attr, node.lineno, "attribute"))
        elif isinstance(node, ast.keyword) and node.arg:
            identifiers.append((node.arg, node.lineno, "keyword argument"))
        elif isinstance(node, ast.alias) and node.asname:
            identifiers.append((node.asname, node.lineno, "import alias"))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            identifiers.append((node.name, node.lineno, "exception name"))
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                identifiers.append((name, node.lineno, "scope name"))
        elif isinstance(node, ast.MatchAs) and node.name:
            identifiers.append((node.name, node.lineno, "pattern name"))
        elif isinstance(node, ast.MatchStar) and node.name:
            identifiers.append((node.name, node.lineno, "pattern name"))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            identifiers.append((node.rest, node.lineno, "pattern name"))

    for ident, lineno, kind in identifiers:
        reasons = spanish_markers(ident, for_identifier=True)
        if reasons:
            violations.append(
                f"{filename}:{lineno}: {kind} {ident!r}: {'; '.join(reasons)}"
            )
        violations.extend(
            hardcoded_token_violations(
                ident,
                filename=filename,
                lineno=lineno,
                context=kind,
                forbidden_commands=forbidden_commands,
                forbidden_confirm=forbidden_confirm,
            )
        )
    return violations


def _find_comment_start(line: str) -> int | None:
    quote: str | None = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote == "'":
            if char == "'":
                if index + 1 < len(line) and line[index + 1] == "'":
                    index += 2
                    continue
                quote = None
        elif quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
        else:
            if char in ("'", '"'):
                quote = char
            elif char == "#" and (index == 0 or line[index - 1] in " \t"):
                return index
        index += 1
    return None


def extract_comments(text: str) -> list[tuple[int, str]]:
    """Extract YAML or dotenv style comments outside quoted strings."""
    comments: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        start = _find_comment_start(line)
        if start is not None:
            comments.append((lineno, line[start:]))
    return comments


def check_config_comments(text: str, *, filename: str = "config.yaml") -> list[str]:
    """Check that comments in YAML config or dotenv files are English."""
    violations: list[str] = []
    for lineno, comment in extract_comments(text):
        reasons = spanish_markers(comment)
        if reasons:
            violations.append(f"{filename}:{lineno}: comment: {'; '.join(reasons)}")
    return violations


def strip_command_tokens(text: str, command_tokens: Iterable[str] = ()) -> str:
    """Blank data-backed command names and aliases for English README checks."""
    result = text
    tokens = sorted({token for token in command_tokens if token}, key=len, reverse=True)
    for token in tokens:
        pattern = re.compile(
            r"(?<![\w/])" + re.escape(token) + r"(?![\w-])", re.IGNORECASE
        )
        result = pattern.sub(lambda match: " " * len(match.group(0)), result)
    if not tokens:
        # Ignore slash-prefixed command-like tokens when data is not present
        # yet, including inside code spans and Markdown tables.
        result = re.sub(
            r"(?<![\w/])/[A-Za-z][A-Za-z0-9_-]*",
            lambda match: " " * len(match.group(0)),
            result,
        )
    return result


def scan_text_spanish(
    text: str,
    *,
    filename: str = "<text>",
    ignore_commands: bool = False,
    command_tokens: Iterable[str] = (),
) -> list[str]:
    """Scan a non-Python text file line by line for Spanish markers."""
    if ignore_commands:
        text = strip_command_tokens(text, command_tokens)
    violations: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        reasons = spanish_markers(line)
        if reasons:
            violations.append(f"{filename}:{lineno}: {'; '.join(reasons)}")
    return violations


def _parse_i18n_json(
    text: str, filename: str, violations: list[str]
) -> dict[str, Any] | None:
    duplicates: list[str] = []

    def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                duplicates.append(key)
            obj[key] = value
        return obj

    try:
        data = json.loads(text, object_pairs_hook=pairs_hook)
    except json.JSONDecodeError as exc:
        violations.append(
            f"{filename}: invalid JSON at {exc.lineno}:{exc.colno}: {exc.msg}"
        )
        return None
    for key in duplicates:
        violations.append(f"{filename}: duplicate JSON key {key!r}")
    if not isinstance(data, dict):
        violations.append(f"{filename}: top-level JSON value must be an object")
        return None
    return data


def _extract_placeholders(
    value: str, *, filename: str, key_path: str, violations: list[str]
) -> set[str]:
    names: set[str] = set()
    try:
        for _literal, field_name, _format_spec, _conversion in string.Formatter().parse(value):
            if field_name is None:
                continue
            if field_name == "" or field_name[0].isdigit():
                violations.append(
                    f"{filename}: positional placeholder at {key_path!r}: {field_name!r}"
                )
                continue
            names.add(field_name)
    except ValueError as exc:
        violations.append(f"{filename}: invalid format string at {key_path!r}: {exc}")
    return names


def _flatten_i18n(
    data: dict[str, Any],
    *,
    filename: str,
    violations: list[str],
    check_spanish_values: bool,
) -> dict[str, str]:
    flat: dict[str, str] = {}

    def walk(obj: dict[str, Any], prefix: str) -> None:
        if not obj and prefix:
            violations.append(f"{filename}: empty object at {prefix!r}")
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else key
            key_reasons = spanish_markers(key, for_identifier=True)
            if key_reasons:
                violations.append(
                    f"{filename}: key {path!r}: {'; '.join(key_reasons)}"
                )
            if isinstance(value, dict):
                walk(value, path)
            elif isinstance(value, str):
                if not value.strip():
                    violations.append(f"{filename}: empty value at {path!r}")
                if check_spanish_values:
                    reasons = spanish_markers(value)
                    if reasons:
                        violations.append(
                            f"{filename}: Spanish value at {path!r}: {'; '.join(reasons)}"
                        )
                flat[path] = value
            else:
                violations.append(
                    f"{filename}: value at {path!r} must be a string or object"
                )

    walk(data, "")
    return flat


def check_i18n_pair(
    en_text: str,
    es_text: str,
    *,
    en_name: str = "i18n/en.json",
    es_name: str = "i18n/es.json",
) -> list[str]:
    """Check JSON validity, duplicate keys, parity and placeholders."""
    violations: list[str] = []
    en_data = _parse_i18n_json(en_text, en_name, violations)
    es_data = _parse_i18n_json(es_text, es_name, violations)
    if en_data is None or es_data is None:
        return violations
    en_flat = _flatten_i18n(
        en_data, filename=en_name, violations=violations, check_spanish_values=True
    )
    es_flat = _flatten_i18n(
        es_data, filename=es_name, violations=violations, check_spanish_values=False
    )
    en_keys = set(en_flat)
    es_keys = set(es_flat)
    for key in sorted(en_keys - es_keys):
        violations.append(f"{es_name}: missing key {key!r} present in {en_name}")
    for key in sorted(es_keys - en_keys):
        violations.append(f"{en_name}: missing key {key!r} present in {es_name}")
    for key in sorted(en_keys & es_keys):
        en_placeholders = _extract_placeholders(
            en_flat[key], filename=en_name, key_path=key, violations=violations
        )
        es_placeholders = _extract_placeholders(
            es_flat[key], filename=es_name, key_path=key, violations=violations
        )
        if en_placeholders != es_placeholders:
            violations.append(
                f"placeholder mismatch at {key!r}: "
                f"{en_name} has {sorted(en_placeholders)}, "
                f"{es_name} has {sorted(es_placeholders)}"
            )
    return violations


def check_i18n_bytes(
    en_raw: bytes,
    es_raw: bytes,
    *,
    en_name: str = "i18n/en.json",
    es_name: str = "i18n/es.json",
) -> list[str]:
    """Check BOM, UTF-8 decoding and the i18n pair rules on raw bytes."""
    violations: list[str] = []

    def decode(raw: bytes, name: str) -> str | None:
        if raw.startswith(b"\xef\xbb\xbf"):
            violations.append(f"{name}: UTF-8 BOM is not allowed")
            raw = raw[3:]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            violations.append(f"{name}: invalid UTF-8: {exc}")
            return None

    en_text = decode(en_raw, en_name)
    es_text = decode(es_raw, es_name)
    if en_text is not None and es_text is not None:
        violations.extend(
            check_i18n_pair(en_text, es_text, en_name=en_name, es_name=es_name)
        )
    return violations


def check_imports(
    source: str, *, category: str, filename: str = "<string>"
) -> list[str]:
    """Check imports against the category whitelist using the AST."""
    if category not in IMPORT_WHITELIST:
        raise ValueError(f"unknown import category: {category}")
    allowed = IMPORT_WHITELIST[category]
    normalized = filename.replace("\\", "/")
    for pattern, modules in IMPORT_WHITELIST.items():
        if "/" in pattern and normalized == pattern:
            allowed = modules
            break
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno}: syntax error: {exc.msg}"]
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in allowed:
                    violations.append(
                        f"{filename}:{node.lineno}: import {alias.name!r} "
                        f"is not allowed in {category} modules"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if category == "script":
                    violations.append(
                        f"{filename}:{node.lineno}: relative imports are not allowed in scripts"
                    )
                continue
            top = (node.module or "").split(".")[0]
            if not top or top not in allowed:
                violations.append(
                    f"{filename}:{node.lineno}: import from {node.module!r} "
                    f"is not allowed in {category} modules"
                )
    return violations


def _python_category(rel: Path) -> str:
    if rel.parts and rel.parts[0] == "tests":
        return "tests"
    if rel.parts and rel.parts[0] == "scripts":
        return "script"
    return "app"


def test_no_emojis_in_workspace_text_files() -> None:
    violations: list[str] = []
    for path, rel in iter_workspace_files():
        text = _read_text(path)
        if text is None:
            continue
        violations.extend(find_emojis(text, filename=rel.as_posix()))
    assert not violations, "\n".join(violations)


def test_spanish_only_in_allowed_paths() -> None:
    command_tokens = load_command_tokens()
    violations: list[str] = []
    for path, rel in iter_workspace_files():
        if path.suffix.lower() == ".py":
            continue
        rel_text = rel.as_posix()
        if is_spanish_allowed(rel_text):
            continue
        text = _read_text(path)
        if text is None:
            continue
        if rel_text == "README.md":
            violations.extend(
                scan_text_spanish(
                    text,
                    filename=rel_text,
                    ignore_commands=True,
                    command_tokens=command_tokens,
                )
            )
        else:
            violations.extend(scan_text_spanish(text, filename=rel_text))
    assert not violations, "\n".join(violations)


def test_python_modules_follow_language_policy() -> None:
    forbidden_commands = load_command_tokens()
    forbidden_confirm = load_confirm_tokens()
    violations: list[str] = []
    for path, rel in iter_workspace_files():
        if path.suffix.lower() != ".py":
            continue
        source = _read_text(path)
        if source is None:
            continue
        rel_text = rel.as_posix()
        violations.extend(
            check_python_source(
                source,
                filename=rel_text,
                is_test=rel.parts[0] == "tests",
                forbidden_commands=forbidden_commands,
                forbidden_confirm=forbidden_confirm,
            )
        )
    assert not violations, "\n".join(violations)


def test_config_and_env_comments_are_english() -> None:
    violations: list[str] = []
    checked = False
    for name in ("config.yaml", ".env.example"):
        path = PROJECT_ROOT / name
        if not path.is_file():
            continue
        checked = True
        text = _read_text(path)
        if text is not None:
            violations.extend(check_config_comments(text, filename=name))
    if not checked:
        pytest.skip("config.yaml and .env.example are not present yet")
    assert not violations, "\n".join(violations)


def test_readme_is_english_and_spanish_readme_is_absent() -> None:
    assert not (PROJECT_ROOT / "README.en.md").exists(), (
        "README.en.md must not exist; README.md is the only README"
    )
    path = PROJECT_ROOT / "README.md"
    assert path.is_file(), "README.md is missing"
    text = _read_text(path)
    assert text is not None
    violations = scan_text_spanish(
        text,
        filename="README.md",
        ignore_commands=True,
        command_tokens=load_command_tokens(),
    )
    assert not violations, "\n".join(violations)


def test_i18n_files_parity_and_placeholders() -> None:
    en_path = PROJECT_ROOT / "i18n" / "en.json"
    es_path = PROJECT_ROOT / "i18n" / "es.json"
    if not en_path.exists() and not es_path.exists():
        pytest.skip("i18n files are not present yet")
    violations: list[str] = []
    if not en_path.is_file():
        violations.append("i18n/en.json: missing file")
    if not es_path.is_file():
        violations.append("i18n/es.json: missing file")
    if not violations:
        violations.extend(
            check_i18n_bytes(en_path.read_bytes(), es_path.read_bytes())
        )
    assert not violations, "\n".join(violations)


def test_import_whitelist_by_ast() -> None:
    violations: list[str] = []
    for path, rel in iter_workspace_files():
        if path.suffix.lower() != ".py":
            continue
        source = _read_text(path)
        if source is None:
            continue
        rel_text = rel.as_posix()
        violations.extend(
            check_imports(
                source,
                category=_python_category(rel),
                filename=rel_text,
            )
        )
    assert not violations, "\n".join(violations)


def test_no_assets_directory() -> None:
    assert not (PROJECT_ROOT / "assets").exists(), (
        "The project must not contain an assets/ directory or VaixTerm OSK resources"
    )


def test_allowlist_paths() -> None:
    for allowed in (
        "i18n/es.json",
        "i18n/fr.json",
        "i18n/de.json",
        "i18n/it.json",
        "i18n/pt-BR.json",
        "i18n/languages.json",
        "PROMPT.md",
        "plan.md",
        "plan-gap-analysis.md",
        "docs/plan.md",
        "docs/device-notes.md",
        "scripts/fixtures/smoke_offline.txt",
        "tests/fixtures/yaml_cases.json",
        "data/lexicon/es.txt",
        "data/lexicon/es.bigrams",
        "data/dict/es.txt",
        "data/keywords.json",
        "data/commands.json",
        "data/systems.json",
    ):
        assert is_spanish_allowed(allowed), allowed
    for disallowed in (
        "core/config.py",
        "README.md",
        "i18n/en.json",
        "data/bios_requirements.json",
        "data/lexicon/en.txt",
        "data/skills/rom-search/SKILL.md",
        "tests/test_policy.py",
        "config.yaml",
    ):
        assert not is_spanish_allowed(disallowed), disallowed


def test_emoji_scanner_detects_runtime_negative_fixtures() -> None:
    samples = [
        "smile " + chr(0x1F600),
        "check " + chr(0x2705),
        "sun " + chr(0x2600),
        "keycap 1" + chr(0x20E3),
        "variation" + chr(0xFE0F),
    ]
    for sample in samples:
        assert find_emojis(sample, filename="fixture.txt"), sample
    clean = "Plain ASCII text with arrows -> and ellipsis ... and KNULLI."
    assert not find_emojis(clean, filename="fixture.txt")


def test_spanish_heuristic_detects_runtime_negative_fixtures() -> None:
    spanish_samples = [
        "Busc\u00e1 el archivo en la consola",
        "Descarg\u00e1 el sistema",
        "el sistema",
        "la consola",
        "archivo",
        "usuario",
        "tambi\u00e9n",
        "configuraci\u00f3n",
        "prefer\u00ed",
        "de la",
        "s" + chr(0xED),
    ]
    for sample in spanish_samples:
        assert spanish_markers(sample), sample
    english_samples = [
        "Search the ROM file",
        "Download the system file",
        "The user opened the console",
        "Configuration and options",
        "No results found",
        "This is a simple test",
        "Cancel the operation",
        "History of the selected system",
        "The archive is ready",
        "Reset the session",
        "Use the keyboard",
        "Language and region",
        "Check the available space",
        "Confirm or cancel",
        "Derived from FrequencyWords under CC-BY-SA 4.0",
        "SHA256 5351ff405b1126ef555791dd4d9798a48e3e9a501a9fc481a9da957752cfb458",
    ]
    for sample in english_samples:
        assert not spanish_markers(sample), sample
    # Isolated accent characters and accent tables are character data.
    assert not spanish_markers("áéíóúüñ")
    assert not spanish_markers("[áéíóú]")


def test_python_scanner_detects_spanish_in_comments_and_docstrings() -> None:
    comment_source = "value = 1  # Busc\u00e1 el archivo\n"
    docstring_source = '"""Descarg\u00e1 el sistema."""\n\nvalue = 1\n'
    for source in (comment_source, docstring_source):
        assert check_python_source(source, filename="sample.py", is_test=False)
        assert check_python_source(source, filename="sample.py", is_test=True)
    english_source = (
        '"""English module docstring."""\n\n'
        "# English comment.\n"
        'MESSAGE = "Search the archive"\n'
    )
    assert not check_python_source(english_source, filename="sample.py", is_test=False)


def test_python_scanner_detects_spanish_identifiers_and_test_names() -> None:
    for source in (
        "archivo = 1\n",
        "def cargar_usuario():\n    pass\n",
        "def test_descargar_archivo():\n    pass\n",
        "configuracion = {}\n",
        "valor = 3\n",
    ):
        violations = check_python_source(source, filename="sample.py", is_test=True)
        assert violations, source


def test_python_scanner_allows_fixture_literals_in_tests_only() -> None:
    source = 'FIXTURE = "Busc\u00e1 el archivo en la consola"\n'
    assert not check_python_source(source, filename="sample.py", is_test=True)
    violations = check_python_source(source, filename="sample.py", is_test=False)
    assert violations, "Spanish string literal must fail in app code"


def test_python_scanner_detects_hardcoded_command_and_confirm_tokens() -> None:
    command_token = "/" + "ay" + "uda"
    confirm_token = "s" + chr(0xED)
    source = (
        f'COMMAND = "{command_token}"\n'
        f'MESSAGE = "{confirm_token}"\n'
        "# Try " + command_token + " or " + confirm_token + "\n"
    )
    violations = check_python_source(
        source,
        filename="sample.py",
        is_test=False,
        forbidden_commands={command_token},
        forbidden_confirm={confirm_token},
    )
    assert len(violations) >= 3, violations
    test_violations = check_python_source(
        source,
        filename="test_sample.py",
        is_test=True,
        forbidden_commands={command_token},
        forbidden_confirm={confirm_token},
    )
    assert len(test_violations) >= 3, "Hardcoded tokens must also fail in tests"
    safe_source = 'PATH = "/ayudas"\nMESSAGE = "simple"\n'
    assert not check_python_source(
        safe_source,
        filename="sample.py",
        is_test=False,
        forbidden_commands={command_token},
        forbidden_confirm={confirm_token},
    )


def test_data_backed_forbidden_token_loaders_when_data_exists() -> None:
    commands_path = PROJECT_ROOT / "data" / "commands.json"
    keywords_path = PROJECT_ROOT / "data" / "keywords.json"
    if not commands_path.is_file() and not keywords_path.is_file():
        pytest.skip("data files are not present yet")
    if commands_path.is_file():
        command_tokens = load_command_tokens()
        assert command_tokens, "Expected Spanish command aliases in data/commands.json"
        assert "/" + "ay" + "uda" in command_tokens
    if keywords_path.is_file():
        confirm_tokens = load_confirm_tokens()
        assert confirm_tokens, "Expected Spanish confirmation words in data/keywords.json"
        assert "s" + chr(0xED) in confirm_tokens


def test_config_comment_scanner_detects_spanish() -> None:
    bad_config = (
        'llm:\n'
        '  api_key: "abc#def"  # prefer\u00ed variable de entorno o .env\n'
    )
    violations = check_config_comments(bad_config, filename="config.yaml")
    assert violations, "Spanish config comment must be detected"
    good_config = (
        'llm:\n'
        '  api_key: "abc#def"  # API key stored in this file.\n'
        '  note: "Busc\u00e1 el archivo"\n'
    )
    assert not check_config_comments(good_config, filename="config.yaml")
    bad_env = "# Descarg\u00e1 el sistema\nANTHROPIC_API_KEY=\n"
    assert check_config_comments(bad_env, filename=".env.example")
    good_env = "# Copy to .env and fill only the variables you need.\nANTHROPIC_API_KEY=\n"
    assert not check_config_comments(good_env, filename=".env.example")


def test_readme_scanner_ignores_command_tokens_and_flags_spanish() -> None:
    command_token = "/" + "ay" + "uda"
    text = f"Use `{command_token}` to open help.\n| `{command_token}` | Help |\n"
    violations = scan_text_spanish(
        text,
        filename="README.md",
        ignore_commands=True,
        command_tokens={command_token},
    )
    assert not violations, violations
    # Even without data-backed tokens, slash command-like tokens are ignored.
    assert not scan_text_spanish(
        text,
        filename="README.md",
        ignore_commands=True,
        command_tokens=(),
    )
    bad_text = "Busc\u00e1 el archivo en la consola.\n"
    assert scan_text_spanish(
        bad_text,
        filename="README.md",
        ignore_commands=True,
        command_tokens={command_token},
    )


def test_i18n_pair_scanner_negative_fixtures() -> None:
    en_good = (
        '{"help": {"title": "Help", "count": "Found {count} items"},'
        ' "menu": {"open": "Open"}}'
    )
    es_good = (
        '{"help": {"title": "Ayuda", "count": "Se encontraron {count} elementos"},'
        ' "menu": {"open": "Abrir"}}'
    )
    assert not check_i18n_pair(en_good, es_good)

    missing_key = (
        '{"help": {"title": "Help"}, "extra": {"value": "Extra"}}'
    )
    violations = check_i18n_pair(
        missing_key,
        '{"help": {"title": "Ayuda"}}',
    )
    assert any("missing key" in item for item in violations), violations

    placeholder_mismatch = (
        '{"count": "Found {count} items"}',
        '{"count": "Se encontraron {total} elementos"}',
    )
    violations = check_i18n_pair(*placeholder_mismatch)
    assert any("placeholder mismatch" in item for item in violations), violations

    positional = (
        '{"count": "Found {} items"}',
        '{"count": "Se encontraron {0} elementos"}',
    )
    violations = check_i18n_pair(*positional)
    assert sum("positional placeholder" in item for item in violations) >= 2

    duplicate = ('{"key": "one", "key": "two"}', '{"key": "Abrir"}')
    violations = check_i18n_pair(*duplicate)
    assert any("duplicate JSON key" in item for item in violations), violations

    empty = ('{"key": ""}', '{"key": "Abrir"}')
    violations = check_i18n_pair(*empty)
    assert any("empty value" in item for item in violations), violations

    bom_violations = check_i18n_bytes(
        b'\xef\xbb\xbf{"key": "value"}',
        b'{"key": "Abrir"}',
    )
    assert any("BOM" in item for item in bom_violations), bom_violations

    en_spanish = ('{"key": "Busc\u00e1 el archivo"}', '{"key": "Abrir"}')
    violations = check_i18n_pair(*en_spanish)
    assert any("Spanish value" in item for item in violations), violations


def test_import_scanner_negative_fixtures() -> None:
    assert not check_imports(
        "from __future__ import annotations\n"
        "import os\n"
        "import rich\n"
        "from core.config import load_config\n"
        "from tools import archive\n",
        category="app",
    )
    assert check_imports("import requests\n", category="app")
    assert check_imports("import pygments\n", category="app")
    assert check_imports("import rich\n", category="script")
    assert check_imports("from core import config\n", category="script")
    assert not check_imports(
        "import os\nimport pytest\nimport yaml\nimport core.config\nimport scripts.fetch_wheels\n",
        category="tests",
    )
    assert check_imports("import requests\n", category="tests")
    assert check_imports("import rich\n", category="tests")
    assert not check_imports(
        "from PIL import Image\n",
        category="app",
        filename="tools/gen_font.py",
    )
    assert check_imports("from PIL import Image\n", category="app")
    assert check_imports(
        "from PIL import Image\n",
        category="app",
        filename="tools/archive.py",
    )
    assert check_imports(
        "from PIL import Image\n",
        category="app",
        filename="foo/tools/gen_font.py",
    )
    assert check_imports(
        "from i18n import SUPPORTED_LANGUAGES\nfrom ui.canvas import Canvas\n",
        category="script",
        filename="scripts/check_i18n.py",
    )
    assert check_imports(
        "from i18n import SUPPORTED_LANGUAGES\n",
        category="script",
    )
