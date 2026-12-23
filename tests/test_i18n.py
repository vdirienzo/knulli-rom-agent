import importlib.util
import json
import logging
import re
from pathlib import Path

import pytest

import i18n
from i18n import (
    LANGUAGE_NAMES,
    SUPPORTED_LANGUAGES,
    CatalogFormatError,
    DuplicateKeyError,
    Translator,
    load_catalog_json,
    normalize_language_tag,
    parse_catalog_json,
    resolve_initial_language,
)
from ui.canvas import Canvas
from ui.font import get_font

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
ES_PATH = ROOT / "i18n" / "es.json"
LANGUAGES_PATH = ROOT / "i18n" / "languages.json"
KEYWORDS_PATH = ROOT / "data" / "keywords.json"
COMMANDS_PATH = ROOT / "data" / "commands.json"
FONT_SIZES = ("small", "normal", "bold", "title", "huge")
LANGUAGE_TAG_LIST = "en|es|fr|de|it|pt-BR|auto"
CARDINAL_LABELS = {
    "en": {"east": "East", "south": "South", "west": "West", "north": "North"},
    "es": {"east": "Este", "south": "Sur", "west": "Oeste", "north": "Norte"},
    "fr": {"east": "Est", "south": "Sud", "west": "Ouest", "north": "Nord"},
    "de": {
        "east": "Ost",
        "south": "S\u00fcd",
        "west": "West",
        "north": "Nord",
    },
    "it": {"east": "Est", "south": "Sud", "west": "Ovest", "north": "Nord"},
    "pt-BR": {
        "east": "Leste",
        "south": "Sul",
        "west": "Oeste",
        "north": "Norte",
    },
}
KEYBOARD_LAYER_LETTERS = {
    "en": "Letters",
    "es": "Letras",
    "fr": "Lettres",
    "de": "Buchstaben",
    "it": "Lettere",
    "pt-BR": "Letras",
}
LANGUAGE_EXONYMS = {
    "en": {
        "en": "English",
        "es": "Spanish",
        "fr": "French",
        "de": "German",
        "it": "Italian",
        "pt-BR": "Portuguese (Brazil)",
    },
    "es": {
        "en": "Ingl\u00e9s",
        "es": "Espa\u00f1ol",
        "fr": "Franc\u00e9s",
        "de": "Alem\u00e1n",
        "it": "Italiano",
        "pt-BR": "Portugu\u00e9s (Brasil)",
    },
    "fr": {
        "en": "Anglais",
        "es": "Espagnol",
        "fr": "Fran\u00e7ais",
        "de": "Allemand",
        "it": "Italien",
        "pt-BR": "Portugais (Br\u00e9sil)",
    },
    "de": {
        "en": "Englisch",
        "es": "Spanisch",
        "fr": "Franz\u00f6sisch",
        "de": "Deutsch",
        "it": "Italienisch",
        "pt-BR": "Portugiesisch (Brasilien)",
    },
    "it": {
        "en": "Inglese",
        "es": "Spagnolo",
        "fr": "Francese",
        "de": "Tedesco",
        "it": "Italiano",
        "pt-BR": "Portoghese (Brasile)",
    },
    "pt-BR": {
        "en": "Ingl\u00eas",
        "es": "Espanhol",
        "fr": "Franc\u00eas",
        "de": "Alem\u00e3o",
        "it": "Italiano",
        "pt-BR": "Portugu\u00eas (Brasil)",
    },
}


def _catalog_path(tag):
    return ROOT / "i18n" / f"{tag}.json"


def _all_catalogs():
    return {
        tag: _flatten(_read_json(_catalog_path(tag)))
        for tag in SUPPORTED_LANGUAGES
    }


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _flatten(data, prefix=""):
    flat = {}
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten(value, dotted))
        else:
            flat[dotted] = value
    return flat


def _placeholders(value):
    return re.findall(r"\{([^{}]*)\}", value)


def _delete_dotted(catalog, dotted):
    parts = dotted.split(".")
    current = catalog
    for part in parts[:-1]:
        current = current[part]
    del current[parts[-1]]


def _write_catalogs(root, catalogs):
    root.mkdir(parents=True, exist_ok=True)
    for tag, data in catalogs.items():
        (root / f"{tag}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )


def test_constants_match_specification():
    assert SUPPORTED_LANGUAGES == ("en", "es", "fr", "de", "it", "pt-BR")
    assert i18n.available_languages() == list(SUPPORTED_LANGUAGES)
    assert set(LANGUAGE_NAMES) == set(SUPPORTED_LANGUAGES)
    assert LANGUAGE_NAMES == {
        "en": "English",
        "es": "Espa\u00f1ol",
        "fr": "Fran\u00e7ais",
        "de": "Deutsch",
        "it": "Italiano",
        "pt-BR": "Portugu\u00eas (Brasil)",
    }


def test_endonyms_cover_all_supported_languages():
    assert set(LANGUAGE_NAMES) == set(SUPPORTED_LANGUAGES)
    for tag in SUPPORTED_LANGUAGES:
        endonym = LANGUAGE_NAMES[tag]
        assert isinstance(endonym, str), tag
        assert endonym.strip(), tag
        assert endonym == endonym.strip(), tag
    assert len(set(LANGUAGE_NAMES.values())) == len(SUPPORTED_LANGUAGES)
    raw = _read_json(LANGUAGES_PATH)
    assert raw == LANGUAGE_NAMES


def test_normalize_language_tag_variants():
    assert normalize_language_tag("en") == "en"
    assert normalize_language_tag("es") == "es"
    assert normalize_language_tag("fr-CA") == "fr"
    assert normalize_language_tag("fr_CA.UTF-8") == "fr"
    assert normalize_language_tag("de-AT") == "de"
    assert normalize_language_tag("it-CH") == "it"
    assert normalize_language_tag("es-419") == "es"
    assert normalize_language_tag("en_US.UTF-8") == "en"
    assert normalize_language_tag("pt") == "pt-BR"
    assert normalize_language_tag("pt_BR") == "pt-BR"
    assert normalize_language_tag("pt-BR") == "pt-BR"
    assert normalize_language_tag("pt-PT") == "pt-BR"
    assert normalize_language_tag("pt_BR.UTF-8") == "pt-BR"
    assert normalize_language_tag("pt_PT.UTF-8@euro") == "pt-BR"
    for value in ("C", "POSIX", "C.UTF-8", "", "   ", "xx", "xx-YY"):
        assert normalize_language_tag(value) is None, value


def test_resolve_initial_language_env_order_and_fallback():
    for tag in SUPPORTED_LANGUAGES:
        assert resolve_initial_language(tag, {}) == (tag, True)
    assert resolve_initial_language("fr_CA", {}) == ("fr", True)
    assert resolve_initial_language("pt_BR.UTF-8", {}) == ("pt-BR", True)
    assert resolve_initial_language("de-AT", {}) == ("de", True)
    assert resolve_initial_language("pt-PT", {}) == ("pt-BR", True)

    assert resolve_initial_language(None, {}) == ("es", False)
    assert resolve_initial_language("", {}) == ("es", False)
    assert resolve_initial_language("auto", {}) == ("es", False)
    assert resolve_initial_language("auto", {"LANGUAGE": "de:en"}) == (
        "de",
        False,
    )
    assert resolve_initial_language("auto", {"LANGUAGE": "fr_FR:de"}) == (
        "fr",
        False,
    )
    assert resolve_initial_language(
        "auto", {"LANGUAGE": "", "LC_ALL": "pt_BR.UTF-8"}
    ) == ("pt-BR", False)
    assert resolve_initial_language("auto", {"LANG": "fr_FR.UTF-8"}) == (
        "fr",
        False,
    )
    assert resolve_initial_language(
        "auto",
        {"LC_ALL": "it_IT.UTF-8", "LC_MESSAGES": "de_DE.UTF-8", "LANG": "fr_FR.UTF-8"},
    ) == ("it", False)
    assert resolve_initial_language(
        "auto",
        {"LC_ALL": "", "LC_MESSAGES": "de_DE.UTF-8", "LANG": "fr_FR.UTF-8"},
    ) == ("de", False)
    assert resolve_initial_language(
        "auto", {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "fr_FR.UTF-8"}
    ) == ("fr", False)
    assert resolve_initial_language("auto", {"LC_ALL": "C", "LANG": "en_US"}) == (
        "es",
        False,
    )
    assert resolve_initial_language("auto", {"LC_ALL": "POSIX"}) == ("es", False)
    assert resolve_initial_language(
        "auto", {"LANGUAGE": "xx_YY", "LANG": "de_DE.UTF-8"}
    ) == ("de", False)
    with pytest.raises(ValueError):
        resolve_initial_language("xx", {})
    with pytest.raises(ValueError):
        Translator("xx")


def test_lazy_catalog_loading(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "i18n"
    _write_catalogs(
        catalog_dir,
        {
            "en": {
                "greeting": "Hello",
                "only_english": "English only",
                "items": {"one": "{count} item", "other": "{count} items"},
                "units": {
                    "b": "B",
                    "kib": "KiB",
                    "mib": "MiB",
                    "gib": "GiB",
                    "tib": "TiB",
                    "mb": "MB",
                },
            },
            "fr": {
                "greeting": "Bonjour",
                "units": {
                    "b": "o",
                    "kib": "Kio",
                    "mib": "Mio",
                    "gib": "Gio",
                    "tib": "Tio",
                    "mb": "Mo",
                },
            },
        },
    )
    calls = []
    real_load_catalog = i18n.load_catalog

    def tracking_load_catalog(lang):
        calls.append(lang)
        return real_load_catalog(lang)

    monkeypatch.setattr(i18n, "I18N_DIR", catalog_dir)
    monkeypatch.setattr(i18n, "load_catalog", tracking_load_catalog)

    translator = Translator("en")
    assert "fr" not in calls
    assert translator._catalogs == {}
    assert translator.t("greeting") == "Hello"
    assert "fr" not in calls

    translator.set_language("fr")
    assert translator.language == "fr"
    assert translator.fixed is True
    assert translator.t("greeting") == "Bonjour"
    assert translator.t("only_english") == "English only"
    assert translator.t("missing.key") == "missing.key"
    assert translator.units() == {
        "b": "o",
        "kib": "Kio",
        "mib": "Mio",
        "gib": "Gio",
        "tib": "Tio",
        "mb": "Mo",
    }

    missing = Translator("de")
    assert missing.t("greeting") == "Hello"
    assert missing.t("missing.key") == "missing.key"


def test_plural_lookup_falls_back_to_other_then_english(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "i18n"
    _write_catalogs(
        catalog_dir,
        {
            "en": {
                "items": {"one": "{count} item", "other": "{count} items"},
                "bags": {"other": "{count} bags"},
                "solo": "solo English",
            },
            "es": {
                "items": {"other": "{count} elementos"},
            },
            "pt": {"base_only": "Base {count}", "items": {"one": "1 item base"}},
            "pt-BR": {
                "exact_only": "Exact {count}",
                "items": {"one": "1 item", "other": "{count} itens"},
            },
        },
    )
    monkeypatch.setattr(i18n, "I18N_DIR", catalog_dir)

    spanish = Translator("es")
    assert spanish.tn("items", 0) == "0 elementos"
    assert spanish.tn("items", 1) == "1 elementos"
    assert spanish.tn("items", 1, count=1) == "1 elementos"
    assert spanish.tn("items", count=2) == "2 elementos"
    assert spanish.tn("items", 2) == "2 elementos"

    german = Translator("de")
    assert german.tn("items", 1) == "1 item"
    assert german.tn("items", 2) == "2 items"
    assert german.tn("bags", 1) == "1 bags"
    assert german.tn("missing", 1) == "missing"

    brazilian = Translator("pt-BR")
    assert brazilian.t("exact_only", count=3) == "Exact 3"
    assert brazilian.t("base_only", count=4) == "Base 4"
    assert brazilian.t("solo") == "solo English"
    assert brazilian.tn("items", 2) == "2 itens"
    assert brazilian.tn("items", 1) == "1 item"


def test_set_language_auto_resolves_without_fixing(monkeypatch):
    monkeypatch.delenv("LANGUAGE", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    translator = Translator("en")
    assert translator.language == "en"
    assert translator.fixed is True

    translator.set_language("auto")
    assert translator.language == "fr"
    assert translator.fixed is False

    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    translator.set_language("auto")
    assert translator.language == "de"
    assert translator.fixed is False

    translator.set_language("pt_BR.UTF-8")
    assert translator.language == "pt-BR"
    assert translator.fixed is True
    with pytest.raises(ValueError):
        translator.set_language("xx")

    explicit_env = Translator("auto", env={"LANG": "it_IT.UTF-8"})
    assert explicit_env.language == "it"
    assert explicit_env.fixed is False
    explicit_env.set_language("en")
    assert explicit_env.fixed is True
    explicit_env.set_language("auto")
    assert explicit_env.language == "it"
    assert explicit_env.fixed is False


def test_translator_initial_language_auto_and_explicit():
    translator = Translator("auto", env={})
    assert translator.language == "es"
    assert translator.fixed is False
    english = Translator("auto", env={"LC_ALL": "en_US.UTF-8"})
    assert english.language == "en"
    explicit = Translator("en")
    assert explicit.language == "en"
    assert explicit.fixed is True
    explicit.set_language("fr_CA")
    assert explicit.language == "fr"
    assert explicit.fixed is True
    explicit.set_language("es")
    assert explicit.language == "es"
    assert Translator("es").available_languages() == list(SUPPORTED_LANGUAGES)
    assert i18n.available_languages() == list(SUPPORTED_LANGUAGES)


def test_catalog_files_have_no_bom_and_are_strict_utf8_json():
    paths = [_catalog_path(tag) for tag in SUPPORTED_LANGUAGES]
    paths.extend((LANGUAGES_PATH, COMMANDS_PATH, KEYWORDS_PATH))
    for path in paths:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), path
        decoded = raw.decode("utf-8")
        data = json.loads(decoded)
        assert isinstance(data, dict)


def test_catalog_parity_and_values():
    en = _read_json(EN_PATH)
    es = _read_json(ES_PATH)
    flat_en = _flatten(en)
    flat_es = _flatten(es)
    assert set(flat_en) == set(flat_es)
    assert len(flat_en) > 100
    for key in flat_en:
        assert isinstance(flat_en[key], str) and flat_en[key].strip()
        assert isinstance(flat_es[key], str) and flat_es[key].strip()


def test_catalog_placeholders_are_named_and_match():
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    identifier = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    for key in en:
        en_placeholders = _placeholders(en[key])
        es_placeholders = _placeholders(es[key])
        assert set(en_placeholders) == set(es_placeholders), key
        assert len(en_placeholders) == len(es_placeholders), key
        for placeholder in en_placeholders + es_placeholders:
            assert identifier.match(placeholder), (key, placeholder)
            assert not placeholder.isdigit(), (key, placeholder)
        for value in (en[key], es[key]):
            assert value.count("{") == value.count("}"), (key, value)
            assert value.count("{") == len(_placeholders(value)), (key, value)


def test_all_six_catalogs_exist_with_identical_keys_and_placeholders():
    catalogs = {}
    for tag in SUPPORTED_LANGUAGES:
        path = _catalog_path(tag)
        assert path.is_file(), path
        catalogs[tag] = _flatten(_read_json(path))
    base = catalogs["en"]
    assert len(base) > 100
    identifier = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    language_command = _language_command()
    for tag in SUPPORTED_LANGUAGES:
        flat = catalogs[tag]
        assert set(flat) == set(base), tag
        for key, english_value in base.items():
            value = flat[key]
            assert isinstance(value, str) and value.strip(), (tag, key)
            expected = _placeholders(english_value)
            actual = _placeholders(value)
            assert set(actual) == set(expected), (tag, key)
            assert len(actual) == len(expected), (tag, key)
            for placeholder in expected + actual:
                assert identifier.match(placeholder), (tag, key, placeholder)
            for template in (english_value, value):
                assert template.count("{") == template.count("}"), (tag, key)
                assert template.count("{") == len(_placeholders(template)), (
                    tag,
                    key,
                )
        for key in (
            "commands.language.usage",
            "language.usage",
            "help.body",
        ):
            assert LANGUAGE_TAG_LIST in flat[key], (tag, key)
        for key, value in flat.items():
            assert "/language" not in value, (tag, key)
        for key in (
            "commands.language.usage",
            "language.usage",
            "help.body",
            "help.notes.language",
        ):
            assert "/lang" in flat[key] or language_command in flat[key], (
                tag,
                key,
            )


def _language_command():
    commands = _read_json(COMMANDS_PATH)["commands"]
    for entry in commands:
        if entry["id"] == "language":
            return entry["name"]
    raise AssertionError("language command missing from data/commands.json")


def test_every_catalog_has_all_six_language_names():
    catalogs = _all_catalogs()
    for catalog_tag in SUPPORTED_LANGUAGES:
        flat = catalogs[catalog_tag]
        expected = LANGUAGE_EXONYMS[catalog_tag]
        assert set(expected) == set(SUPPORTED_LANGUAGES)
        for tag in SUPPORTED_LANGUAGES:
            key = f"languages.{tag}"
            assert key in flat, (catalog_tag, key)
            value = flat[key]
            assert isinstance(value, str) and value.strip(), (catalog_tag, key)
            assert value == expected[tag], (catalog_tag, key)


def test_every_character_of_every_catalog_has_a_glyph_at_every_size():
    fonts = {size: get_font(size) for size in FONT_SIZES}
    fallbacks = {size: font.glyph("?") for size, font in fonts.items()}
    for tag, flat in _all_catalogs().items():
        characters = set("".join(flat.values()))
        for size in FONT_SIZES:
            font = fonts[size]
            fallback = fallbacks[size]
            missing = []
            for char in sorted(characters):
                if char == "?":
                    font.glyph(char)
                    continue
                if font.glyph(char) is fallback:
                    missing.append(char)
            assert not missing, (
                tag,
                size,
                [f"U+{ord(char):04X}" for char in missing],
            )


def test_catalog_has_no_emojis():
    emoji_ranges = (
        (0x1F000, 0x1FAFF),
        (0x2600, 0x27BF),
        (0xFE00, 0xFE0F),
        (0x1F1E6, 0x1F1FF),
    )
    paths = [_catalog_path(tag) for tag in SUPPORTED_LANGUAGES]
    paths.append(LANGUAGES_PATH)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for char in text:
            code = ord(char)
            assert char not in ("\u200d", "\ufe0f"), path
            for start, end in emoji_ranges:
                assert not (start <= code <= end), (path, hex(code))


def test_spanish_catalog_uses_voseo_and_english_catalog_does_not():
    es_values = "\n".join(_flatten(_read_json(ES_PATH)).values())
    en_values = "\n".join(_flatten(_read_json(EN_PATH)).values())
    voseo_forms = (
        "Eleg\u00ed",
        "Descarg\u00e1",
        "Busc\u00e1",
        "Ten\u00e9s",
        "Prob\u00e1",
        "Us\u00e1",
        "Cancel" + chr(0xE1),
        "Limpi\u00e1",
        "Sal\u00ed",
    )
    for form in voseo_forms:
        assert form in es_values, form
        assert form not in en_values, form


def test_help_hints_include_positional_and_knulli_labels():
    catalogs = _all_catalogs()
    for tag in SUPPORTED_LANGUAGES:
        flat = catalogs[tag]
        labels = CARDINAL_LABELS[tag]
        help_text = "\n".join(
            value for key, value in flat.items() if not key.startswith("canvas.")
        )
        assert f"{labels['east']} (A)" in flat["hints.keyboard"], tag
        assert f"{labels['north']} (X)" in flat["hints.keyboard"], tag
        for label in ("Start", "Select"):
            assert label in flat["hints.keyboard"], (tag, label)
        assert "Esc/Select" in flat["hints.confirmation"], tag
        assert not re.search(
            r"(?<!\w)" + re.escape(labels["west"]) + r"(?!\w)",
            help_text,
            re.IGNORECASE,
        ), (tag, labels["west"])
        expected_buttons = {"east": "A", "south": "B", "west": "Y", "north": "X"}
        for name, label in expected_buttons.items():
            assert flat[f"canvas.buttons.{name}"] == label, (tag, name)
        for key in (
            "overview",
            "line_prompt",
            "line_keyboard",
            "line_selection",
            "line_confirm",
            "line_busy",
        ):
            text = flat[f"canvas.help.{key}"]
            for direction in ("east", "south", "west", "north"):
                word = labels[direction]
                assert not re.search(
                    r"(?<!\w)" + re.escape(word) + r"(?!\w)", text
                ), (tag, key, word)
        assert flat["keyboard.layers.letters"] == KEYBOARD_LAYER_LETTERS[tag], tag


def test_keyboard_layer_and_action_labels_exist_in_all_six_languages():
    catalogs = _all_catalogs()
    en = catalogs["en"]
    layer_keys = [
        "keyboard.layers.letters",
        "keyboard.layers.accents",
        "keyboard.layers.symbols",
        "keyboard.layers.commands",
        "keyboard.layers.close",
    ]
    for tag in SUPPORTED_LANGUAGES:
        flat = catalogs[tag]
        layers = [flat[key] for key in layer_keys]
        assert len(set(layers)) == 5, tag
        assert flat["keyboard.close"], tag
        assert flat["keyboard.quit"], tag
        assert flat["keyboard.cancel"], tag
        assert flat["keyboard.close"] != flat["keyboard.layers.close"], tag
        assert flat["keyboard.quit"] != flat["keyboard.layers.close"], tag
        assert flat["keyboard.close"] != flat["keyboard.cancel"], tag
        assert flat["keyboard.quit"] != flat["keyboard.cancel"], tag
    for tag in SUPPORTED_LANGUAGES[1:]:
        flat = catalogs[tag]
        for key in (
            "keyboard.close",
            "keyboard.quit",
            "keyboard.cancel",
            "keyboard.recent_none",
            "confirm.confirm",
            "confirm.cancel",
        ):
            assert flat[key] != en[key], (tag, key)


def test_settings_screen_keys_exist_in_all_six_catalogs_with_matching_placeholders():
    catalogs = _all_catalogs()
    # Every key of the settings screen with its English text.
    expected_english = {
        "canvas.home.settings": "Settings",
        "settings.title": "Settings",
        "settings.language": "Language",
        "settings.language_auto": "Auto",
        "settings.theme": "Theme",
        "settings.max_results": "Results per search",
        "settings.region": "Preferred region",
        "settings.predictor": "Autocomplete",
        "settings.dats": "DAT verification",
        "settings.large_file_mb": "Large file warning",
        "settings.large_file_value": "{size} MB",
        "settings.restore_defaults": "Restore defaults",
        "settings.on": "ON",
        "settings.off": "OFF",
        "settings.status_saved": "Saved",
        "settings.status_save_error": "Could not save the settings.",
        "settings.status_error": "The action could not be completed.",
        "settings.status_read_only": "Read-only mode: changes are not saved.",
        "settings.status_read_only_action": (
            "This action is not available in read-only mode."
        ),
        "settings.confirm_title": "Confirm",
        "settings.confirm_restore": "Restore the default settings?",
        "settings.confirm_cancel": "Cancel",
        "settings.confirm_ok": "Confirm",
        "settings.done_restore": "Default settings restored.",
        "hints.settings_move": "Move",
        "hints.settings_change": "Change",
        "hints.settings_select": "Select",
        "hints.settings_back": "Back",
        "hints.settings_page": "Page",
    }
    # Keys whose text may legitimately be the same string as the English one.
    shared_text = {"settings.language_auto", "settings.large_file_value"}
    for tag in SUPPORTED_LANGUAGES:
        flat = catalogs[tag]
        for key, english in expected_english.items():
            assert key in flat, f"missing in {tag}: {key}"
            assert isinstance(flat[key], str) and flat[key].strip(), (tag, key)
            assert _placeholders(flat[key]) == _placeholders(english), (
                tag,
                key,
            )
            if tag == "en":
                assert flat[key] == english, key
            elif key not in shared_text:
                assert flat[key] != english, (tag, key)


def test_home_action_and_settings_labels_fit_in_all_six_languages():
    canvas = Canvas(640, 480)
    home_action_keys = (
        "canvas.home.search",
        "canvas.home.history",
        "canvas.home.exit",
        "canvas.home.settings",
    )
    settings_label_keys = (
        "settings.language",
        "settings.theme",
        "settings.max_results",
        "settings.region",
        "settings.predictor",
        "settings.dats",
        "settings.large_file_mb",
        "settings.restore_defaults",
    )
    settings_hint_keys = (
        "hints.settings_move",
        "hints.settings_change",
        "hints.settings_select",
        "hints.settings_back",
        "hints.settings_page",
    )
    for lang in SUPPORTED_LANGUAGES:
        translator = Translator(lang)
        for key in home_action_keys:
            label = translator.t(key)
            assert label != key, f"missing in {lang}: {key}"
            assert canvas.text_width(label, "normal") <= 123, (
                lang,
                key,
                label,
            )
        for key in settings_label_keys:
            label = translator.t(key)
            assert label != key, f"missing in {lang}: {key}"
            assert canvas.text_width(label, "normal") <= 300, (
                lang,
                key,
                label,
            )
        for key in settings_hint_keys:
            hint = translator.t(key)
            assert hint != key, f"missing in {lang}: {key}"
            assert canvas.text_width(hint, "normal") <= 612, (
                lang,
                key,
                hint,
            )
            assert canvas.text_width(hint, "small") <= 612, (
                lang,
                key,
                hint,
            )


def _load_repository_validator():
    script = ROOT / "scripts" / "check_i18n.py"
    spec = importlib.util.spec_from_file_location(
        "check_i18n_repository_under_test", script
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_validator_is_clean_on_the_repository():
    validator = _load_repository_validator()
    assert validator.validate(ROOT, require_all=True) == []


def test_strict_loader_rejects_duplicates_bom_and_non_object(tmp_path):
    with pytest.raises(DuplicateKeyError):
        parse_catalog_json('{"a": "1", "a": "2"}')
    with pytest.raises(ValueError):
        parse_catalog_json('{"a": "1", "a": "2"}')
    with pytest.raises(CatalogFormatError):
        parse_catalog_json("\ufeff{}")
    with pytest.raises(CatalogFormatError):
        parse_catalog_json('["not", "an", "object"]')
    with pytest.raises(CatalogFormatError):
        parse_catalog_json("{broken")

    duplicate_file = tmp_path / "duplicate.json"
    duplicate_file.write_text('{"a": "1", "a": "2"}', encoding="utf-8")
    with pytest.raises(DuplicateKeyError):
        load_catalog_json(duplicate_file)

    bom_file = tmp_path / "bom.json"
    bom_file.write_bytes(b'\xef\xbb\xbf{"a": "1"}')
    with pytest.raises(CatalogFormatError):
        load_catalog_json(bom_file)

    invalid_utf8 = tmp_path / "bad.json"
    invalid_utf8.write_bytes(b'{"a": "\xff"}')
    with pytest.raises(CatalogFormatError):
        load_catalog_json(invalid_utf8)


def test_translation_fallback_to_english_then_key(caplog):
    translator = Translator("es")
    spanish_value = translator.t("errors.internal")
    assert spanish_value != "errors.internal"
    assert spanish_value != "An internal error occurred."
    _delete_dotted(translator._catalogs["es"], "errors.internal")
    with caplog.at_level(logging.WARNING):
        assert translator.t("errors.internal") == "An internal error occurred."
    assert any("errors.internal" in record.getMessage() for record in caplog.records)

    caplog.clear()
    _delete_dotted(translator._catalogs["en"], "errors.internal")
    with caplog.at_level(logging.WARNING):
        assert translator.t("errors.internal") == "errors.internal"
    assert any("errors.internal" in record.getMessage() for record in caplog.records)

    missing_file_translator = Translator("en")
    assert missing_file_translator.available_languages() == list(SUPPORTED_LANGUAGES)


def test_interpolation_and_missing_placeholders_do_not_crash():
    translator = Translator("en")
    assert (
        translator.t(
            "local.understood", title="Super Mario World", system="snes"
        )
        == "Understood: Super Mario World (snes). Searching..."
    )
    partial = translator.t("local.understood", title="Super Mario World")
    assert "Super Mario World" in partial
    assert "{system}" in partial
    extra = translator.t("errors.internal", unused="value")
    assert extra == "An internal error occurred."
    missing_key = translator.t("no.such.key", name="x")
    assert missing_key == "no.such.key"


def test_all_translation_literals_used_in_i18n_code_exist():
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    source = (ROOT / "i18n" / "__init__.py").read_text(encoding="utf-8")
    keys = set(re.findall(r"""\.t\(\s*["']([^"']+)["']""", source))
    for key in keys:
        assert key in en, key
        assert key in es, key


def test_commands_data_schema_and_canonical_ids():
    payload = _read_json(COMMANDS_PATH)
    assert payload["schema_version"] == 1
    commands = payload["commands"]
    assert isinstance(commands, list)
    assert [entry["id"] for entry in commands] == [
        "help",
        "systems",
        "history",
        "cancel",
        "clear",
        "language",
        "space",
        "exit",
    ]
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    all_tokens = []
    english_routes = set()
    for entry in commands:
        assert set(entry) == {"id", "name", "aliases", "i18n_key", "usage_key"}
        assert entry["id"].isascii() and entry["id"].islower()
        assert isinstance(entry["name"], str) and entry["name"].startswith("/")
        assert isinstance(entry["aliases"], list) and entry["aliases"]
        for alias in entry["aliases"]:
            assert isinstance(alias, str) and alias.startswith("/")
            assert alias != entry["name"]
            english_routes.add(alias.lower())
        all_tokens.append(entry["name"])
        all_tokens.extend(entry["aliases"])
        assert entry["i18n_key"] in en and entry["i18n_key"] in es
        assert entry["usage_key"] in en and entry["usage_key"] in es
        assert en[entry["i18n_key"]] != entry["i18n_key"]
        assert en[entry["usage_key"]].startswith("/")
        assert es[entry["usage_key"]].startswith("/")
    assert len({token.casefold() for token in all_tokens}) == len(all_tokens)
    expected_english_routes = {
        "/help",
        "/systems",
        "/history",
        "/cancel",
        "/clear",
        "/lang",
        "/space",
        "/exit",
        "/quit",
    }
    assert expected_english_routes <= english_routes
    assert len(commands) == 8


def test_keywords_data_schema_and_content():
    payload = _read_json(KEYWORDS_PATH)
    assert payload["schema_version"] == 1
    required = {
        "intent_verbs",
        "regions",
        "confirm_yes",
        "confirm_no",
        "release_tags",
        "detection_stopwords",
        "ordinals",
        "size_words",
    }
    assert required <= set(payload)

    intent = payload["intent_verbs"]
    assert set(intent) == {"download", "search"}
    for action in ("download", "search"):
        assert set(intent[action]) == {"en", "es"}
        for lang in ("en", "es"):
            entries = intent[action][lang]
            assert isinstance(entries, list) and len(entries) >= 5
            assert all(isinstance(item, str) and item.strip() for item in entries)
            assert len(set(entries)) == len(entries)
    for token in ("get", "download", "fetch", "grab", "install"):
        assert token in intent["download"]["en"]
    for token in ("find", "search"):
        assert token in intent["search"]["en"]

    confirm_yes = payload["confirm_yes"]
    confirm_no = payload["confirm_no"]
    assert isinstance(confirm_yes, list) and isinstance(confirm_no, list)
    assert len(confirm_yes) >= 10 and len(confirm_no) >= 4
    for entries in (confirm_yes, confirm_no):
        assert all(isinstance(item, str) and item.strip() for item in entries)
        assert all(item == item.strip() for item in entries)
        assert len(set(entries)) == len(entries)
    for token in ("yes", "y", "s", "confirm", "ok"):
        assert token in confirm_yes
    for token in ("no", "n", "cancel"):
        assert token in confirm_no
    assert not (set(confirm_yes) & set(confirm_no))

    regions = payload["regions"]
    assert set(regions) == {"en", "es"}
    assert set(regions["en"]) == set(regions["es"])
    for name in (
        "USA",
        "World",
        "Europe",
        "Japan",
        "France",
        "Germany",
        "Korea",
        "Spain",
        "Italy",
        "Brazil",
        "Australia",
    ):
        assert name in regions["en"]
    for lang in ("en", "es"):
        for name, aliases in regions[lang].items():
            assert isinstance(aliases, list) and aliases
            assert all(isinstance(alias, str) and alias.strip() for alias in aliases)
    assert regions["en"] != regions["es"]

    tags = payload["release_tags"]
    assert isinstance(tags, list) and tags
    assert all(isinstance(tag, str) and tag.strip() for tag in tags)
    for tag in (
        "USA",
        "Europe",
        "Japan",
        "World",
        "Rev",
        "Beta",
        "Proto",
        "Sample",
        "BIOS",
        "Disc",
        "Disk",
        "CD",
        "En",
        "Fr",
    ):
        assert tag in tags

    stopwords = payload["detection_stopwords"]
    assert set(stopwords) == {"en", "es"}
    for lang in ("en", "es"):
        entries = stopwords[lang]
        assert isinstance(entries, list) and len(entries) >= 30
        assert all(isinstance(item, str) and item.strip() for item in entries)
        assert len(set(entries)) == len(entries)
    for token in ("the", "and", "for"):
        assert token in stopwords["en"]
    assert "the" not in stopwords["es"]
    assert len(set(stopwords["es"]) - set(stopwords["en"])) >= 30

    ordinals = payload["ordinals"]
    assert set(ordinals) == {"en", "es"}
    assert set(ordinals["en"]) == set(ordinals["es"])
    for key in ("first", "second", "third", "fourth", "fifth", "last"):
        for lang in ("en", "es"):
            values = ordinals[lang][key]
            assert isinstance(values, list) and values
            assert all(isinstance(item, str) and item.strip() for item in values)
    assert "first" in ordinals["en"]["first"]
    assert "last" in ordinals["en"]["last"]

    size_words = payload["size_words"]
    assert set(size_words) == {"en", "es"}
    for lang in ("en", "es"):
        assert set(size_words[lang]) == {"smallest", "largest"}
        for key in ("smallest", "largest"):
            values = size_words[lang][key]
            assert isinstance(values, list) and values
            assert all(isinstance(item, str) and item.strip() for item in values)
    assert "smallest" in size_words["en"]["smallest"]
    assert "largest" in size_words["en"]["largest"]
