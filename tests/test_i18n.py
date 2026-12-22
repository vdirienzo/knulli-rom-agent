import json
import logging
import re
from pathlib import Path

import pytest

import i18n
from i18n import (
    AUTO_CONFIDENCE_MIN,
    AUTO_MARGIN_MIN,
    AUTO_MIN_TOKENS,
    AUTO_SWITCH_TURNS,
    SUPPORTED_LANGUAGES,
    CatalogFormatError,
    DuplicateKeyError,
    Translator,
    load_catalog_json,
    parse_catalog_json,
    resolve_initial_language,
)
from ui.canvas import Canvas

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
ES_PATH = ROOT / "i18n" / "es.json"
KEYWORDS_PATH = ROOT / "data" / "keywords.json"
COMMANDS_PATH = ROOT / "data" / "commands.json"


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


def _vocab(keywords, lang):
    words = set()
    for word in keywords["detection_stopwords"][lang]:
        if isinstance(word, str) and word.strip():
            words.add(i18n.fold_text(word))
    for group in keywords["intent_verbs"].values():
        for word in group[lang]:
            if isinstance(word, str) and word.strip():
                words.add(i18n.fold_text(word))
    return words


def _distinct_words(keywords, lang, count=4, min_length=3):
    other = "es" if lang == "en" else "en"
    other_vocab = _vocab(keywords, other)
    picked = []
    seen = set()
    for word in keywords["detection_stopwords"][lang]:
        if not isinstance(word, str) or not word.isalpha():
            continue
        if len(word) < min_length:
            continue
        folded = i18n.fold_text(word)
        if folded in other_vocab or folded in seen:
            continue
        seen.add(folded)
        picked.append(word)
        if len(picked) >= count:
            break
    return picked


def _natural_phrase(keywords, lang, word_count=4):
    words = _distinct_words(keywords, lang, count=word_count)
    assert len(words) == word_count
    return " ".join(words) + " Super Mario World"


def _title_with_tag(keywords):
    tag = None
    for candidate in keywords["release_tags"]:
        if i18n.fold_text(candidate) == "usa":
            tag = candidate
            break
    assert tag is not None
    return f"Super Mario World ({tag})"


def test_constants_match_specification():
    assert SUPPORTED_LANGUAGES == ("en", "es")
    assert AUTO_SWITCH_TURNS == 3
    assert AUTO_CONFIDENCE_MIN == 0.8
    assert AUTO_MARGIN_MIN == 0.25
    assert AUTO_MIN_TOKENS == 2
    assert i18n.available_languages() == ["en", "es"]


def test_catalog_files_have_no_bom_and_are_strict_utf8_json():
    for path in (EN_PATH, ES_PATH, COMMANDS_PATH, KEYWORDS_PATH):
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


def test_catalog_has_no_emojis():
    emoji_ranges = (
        (0x1F000, 0x1FAFF),
        (0x2600, 0x27BF),
        (0xFE00, 0xFE0F),
        (0x1F1E6, 0x1F1FF),
    )
    for path in (EN_PATH, ES_PATH):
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
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    es_help = "\n".join(
        value for key, value in es.items() if not key.startswith("canvas.")
    )
    en_help = "\n".join(
        value for key, value in en.items() if not key.startswith("canvas.")
    )
    assert "Este (A)" in es_help
    assert "Norte (X)" in es_help
    for label in ("Start", "Select"):
        assert label in es["hints.keyboard"]
        assert label in en["hints.keyboard"]
    assert "Esc/Select" in es["hints.confirmation"]
    assert "Esc/Select" in en["hints.confirmation"]
    assert "oeste" not in es_help.lower()
    assert "west" not in en_help.lower()
    expected_buttons = {"east": "A", "south": "B", "west": "Y", "north": "X"}
    for name, label in expected_buttons.items():
        assert es[f"canvas.buttons.{name}"] == label
        assert en[f"canvas.buttons.{name}"] == label
    for key in (
        "overview",
        "line_prompt",
        "line_keyboard",
        "line_selection",
        "line_confirm",
        "line_busy",
    ):
        es_text = es[f"canvas.help.{key}"]
        en_text = en[f"canvas.help.{key}"]
        for word in ("Este", "Sur", "Norte", "Oeste"):
            assert word not in es_text, (key, word)
        for word in ("East", "South", "North", "West"):
            assert word not in en_text, (key, word)
    es_layers = es["keyboard.layers.letters"]
    assert es_layers == "Letras"


def test_keyboard_layer_and_action_labels_exist_in_both_languages():
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    layer_keys = [
        "keyboard.layers.letters",
        "keyboard.layers.accents",
        "keyboard.layers.symbols",
        "keyboard.layers.commands",
        "keyboard.layers.close",
    ]
    for flat in (en, es):
        layers = [flat[key] for key in layer_keys]
        assert len(set(layers)) == 5
        assert flat["keyboard.close"]
        assert flat["keyboard.quit"]
        assert flat["keyboard.cancel"]
        assert flat["keyboard.close"] != flat["keyboard.layers.close"]
        assert flat["keyboard.quit"] != flat["keyboard.layers.close"]
        assert flat["keyboard.close"] != flat["keyboard.cancel"]
        assert flat["keyboard.quit"] != flat["keyboard.cancel"]
    assert es["keyboard.close"] != en["keyboard.close"]
    assert es["keyboard.quit"] != en["keyboard.quit"]
    assert es["keyboard.cancel"] != en["keyboard.cancel"]
    assert es["keyboard.recent_none"] != en["keyboard.recent_none"]
    assert es["confirm.confirm"] != en["confirm.confirm"]
    assert es["confirm.cancel"] != en["confirm.cancel"]


def test_settings_screen_keys_exist_in_both_catalogs_with_matching_placeholders():
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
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
    # Keys whose Spanish text is the same string as the English one.
    shared_text = {"settings.language_auto", "settings.large_file_value"}
    for key, english in expected_english.items():
        assert key in en, f"missing in en: {key}"
        assert key in es, f"missing in es: {key}"
        assert en[key] == english, key
        assert isinstance(es[key], str) and es[key].strip(), key
        assert _placeholders(es[key]) == _placeholders(english), key
        if key not in shared_text:
            assert es[key] != english, key


def test_home_action_labels_fit_four_buttons():
    canvas = Canvas(640, 480)
    home_action_keys = (
        "canvas.home.search",
        "canvas.home.history",
        "canvas.home.exit",
        "canvas.home.settings",
    )
    for lang in ("en", "es"):
        translator = Translator(lang)
        for key in home_action_keys:
            label = translator.t(key)
            assert label != key, f"missing in {lang}: {key}"
            assert canvas.text_width(label, "normal") <= 123, (lang, key, label)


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
    assert missing_file_translator.available_languages() == ["en", "es"]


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


def test_resolve_initial_language_precedence_and_locale_fallback():
    assert resolve_initial_language("en", {}) == ("en", True)
    assert resolve_initial_language("es", {}) == ("es", True)
    assert resolve_initial_language("auto", {}) == ("es", False)
    assert resolve_initial_language("auto", {"LANG": "es_AR.UTF-8"}) == (
        "es",
        False,
    )
    assert resolve_initial_language("auto", {"LANG": "en_US.UTF-8"}) == (
        "en",
        False,
    )
    assert resolve_initial_language(
        "auto",
        {"LC_ALL": "en_GB.UTF-8", "LC_MESSAGES": "es_ES.UTF-8", "LANG": "es_ES.UTF-8"},
    ) == ("en", False)
    assert resolve_initial_language(
        "auto",
        {"LC_ALL": "", "LC_MESSAGES": "en_US.UTF-8", "LANG": "es_ES.UTF-8"},
    ) == ("en", False)
    assert resolve_initial_language(
        "auto", {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "es_ES.UTF-8"}
    ) == ("es", False)
    assert resolve_initial_language("auto", {"LC_ALL": "C", "LANG": "en_US"}) == (
        "es",
        False,
    )
    assert resolve_initial_language("auto", {"LC_ALL": "POSIX"}) == ("es", False)
    assert resolve_initial_language("auto", {"LANG": "fr_FR.UTF-8"}) == (
        "es",
        False,
    )
    with pytest.raises(ValueError):
        resolve_initial_language("fr", {})
    with pytest.raises(ValueError):
        Translator("fr")


def test_translator_initial_language_auto_and_explicit():
    translator = Translator("auto", env={})
    assert translator.language == "es"
    assert translator.fixed is False
    assert translator.auto_enabled is True
    english = Translator("auto", env={"LC_ALL": "en_US.UTF-8"})
    assert english.language == "en"
    explicit = Translator("en")
    assert explicit.language == "en"
    assert explicit.fixed is True
    assert explicit.auto_enabled is False
    with pytest.raises(ValueError):
        explicit.set_language("fr")
    explicit.set_language("es")
    assert explicit.language == "es"


def test_detect_language_scores_and_ambiguous_input():
    keywords = _read_json(KEYWORDS_PATH)
    translator = Translator("auto", env={}, keywords=keywords)
    english_text = _natural_phrase(keywords, "en", 4)
    spanish_text = _natural_phrase(keywords, "es", 4)
    lang, confidence = translator.detect_language(english_text)
    assert lang == "en"
    assert 0.8 <= confidence <= 1.0
    lang, confidence = translator.detect_language(spanish_text)
    assert lang == "es"
    assert 0.8 <= confidence <= 1.0

    en_word = _distinct_words(keywords, "en", 1)[0]
    es_word = _distinct_words(keywords, "es", 1)[0]
    assert translator.detect_language(f"{en_word} {es_word}") == (None, 0.0)
    assert translator.detect_language("") == (None, 0.0)
    assert translator.detect_language("   ...") == (None, 0.0)
    assert translator.detect_language("Mario 123") == (None, 0.0)

    accented_spanish = "\u00bf" + spanish_text + "?"
    lang, confidence = translator.detect_language(accented_spanish)
    assert lang == "es"
    assert confidence >= AUTO_CONFIDENCE_MIN


def test_auto_switch_requires_three_consecutive_qualifying_turns():
    keywords = _read_json(KEYWORDS_PATH)
    english_text = _natural_phrase(keywords, "en", 4)
    translator = Translator("auto", env={}, keywords=keywords)
    assert translator.language == "es"
    assert translator.observe_user_text(english_text) is False
    assert translator.observe_user_text(english_text) is False
    assert translator.language == "es"
    assert translator.observe_user_text(english_text) is True
    assert translator.language == "en"
    assert translator.observe_user_text(english_text) is False

    spanish_text = _natural_phrase(keywords, "es", 4)
    assert translator.observe_user_text(spanish_text) is False
    assert translator.observe_user_text(spanish_text) is False
    assert translator.observe_user_text(spanish_text) is True
    assert translator.language == "es"


def test_auto_switch_same_language_and_doubtful_turns_reset_counter():
    keywords = _read_json(KEYWORDS_PATH)
    english_text = _natural_phrase(keywords, "en", 4)
    spanish_text = _natural_phrase(keywords, "es", 4)
    translator = Translator("auto", env={}, keywords=keywords)
    translator.observe_user_text(english_text)
    translator.observe_user_text(english_text)
    translator.observe_user_text(spanish_text)
    assert translator.observe_user_text(english_text) is False
    assert translator.observe_user_text(english_text) is False
    assert translator.language == "es"
    assert translator.observe_user_text(english_text) is True
    assert translator.language == "en"

    other = Translator("auto", env={}, keywords=keywords)
    other.observe_user_text(english_text)
    other.observe_user_text(english_text)
    en_word = _distinct_words(keywords, "en", 1)[0]
    es_word = _distinct_words(keywords, "es", 1)[0]
    assert other.observe_user_text(f"{en_word} {es_word}") is False
    assert other.observe_user_text(english_text) is False
    assert other.observe_user_text(english_text) is False
    assert other.language == "es"
    assert other.observe_user_text(english_text) is True
    assert other.language == "en"


def test_auto_switch_resets_on_commands_urls_paths_titles_and_short_text():
    keywords = _read_json(KEYWORDS_PATH)
    commands = _read_json(COMMANDS_PATH)["commands"]
    english_text = _natural_phrase(keywords, "en", 4)
    non_natural = [
        "",
        "   ",
        commands[0]["name"],
        commands[0]["name"] + " mario",
        "https://example.com/game.bin",
        "http://archive.org/download/item/file.zip",
        "game.zip",
        "/tmp/game",
        "roms/snes/game.zip",
        _title_with_tag(keywords),
        _title_with_tag(keywords) + " (Rev 1)",
        "Super Mario World (v1.1)",
        "Super Mario World [T+Eng]",
        "Super Mario World",
        "The Legend of Zelda",
        _distinct_words(keywords, "en", 1)[0],
    ]
    for text in non_natural:
        translator = Translator("auto", env={}, keywords=keywords)
        assert translator.is_natural_text(text) is False, text
        for _ in range(5):
            assert translator.observe_user_text(text) is False, text
        assert translator.language == "es", text

    for bad in ("https://example.com/game.bin", "game.zip", _title_with_tag(keywords)):
        translator = Translator("auto", env={}, keywords=keywords)
        translator.observe_user_text(english_text)
        translator.observe_user_text(english_text)
        assert translator.observe_user_text(bad) is False
        assert translator.observe_user_text(english_text) is False
        assert translator.observe_user_text(english_text) is False
        assert translator.language == "es"
        assert translator.observe_user_text(english_text) is True
        assert translator.language == "en"


def test_auto_switch_thresholds_confidence_and_margin(monkeypatch):
    keywords = _read_json(KEYWORDS_PATH)
    translator = Translator("auto", env={}, keywords=keywords)
    en_words = _distinct_words(keywords, "en", 5)
    es_words = _distinct_words(keywords, "es", 2)
    mixed_low_confidence = " ".join(en_words[:3] + es_words) + " Super Mario World"
    for _ in range(4):
        assert translator.observe_user_text(mixed_low_confidence) is False
    assert translator.language == "es"

    stable = Translator("auto", env={}, keywords=keywords)
    high_confidence = " ".join(en_words[:5] + es_words[:1]) + " Super Mario World"
    lang, confidence = stable.detect_language(high_confidence)
    assert lang == "en"
    assert confidence >= AUTO_CONFIDENCE_MIN
    monkeypatch.setattr(i18n, "AUTO_MARGIN_MIN", 0.99)
    for _ in range(4):
        assert stable.observe_user_text(high_confidence) is False
    assert stable.language == "es"


def test_fixed_and_explicit_languages_never_auto_switch():
    keywords = _read_json(KEYWORDS_PATH)
    english_text = _natural_phrase(keywords, "en", 4)
    spanish_text = _natural_phrase(keywords, "es", 4)

    fixed_auto = Translator(
        "auto", env={"LANG": "es_ES.UTF-8"}, keywords=keywords, fixed=True
    )
    assert fixed_auto.language == "es"
    assert fixed_auto.fixed is True
    for _ in range(5):
        assert fixed_auto.observe_user_text(english_text) is False
    assert fixed_auto.language == "es"

    explicit_en = Translator("en", keywords=keywords)
    for _ in range(5):
        assert explicit_en.observe_user_text(spanish_text) is False
    assert explicit_en.language == "en"

    explicit_es = Translator("es", keywords=keywords)
    for _ in range(5):
        assert explicit_es.observe_user_text(english_text) is False
    assert explicit_es.language == "es"

    changed = Translator("auto", env={}, keywords=keywords)
    changed.set_language("en")
    for _ in range(4):
        assert changed.observe_user_text(spanish_text) is False
    assert changed.language == "en"
    changed.enable_auto()
    assert changed.observe_user_text(spanish_text) is False
    assert changed.observe_user_text(spanish_text) is False
    assert changed.language == "en"
    assert changed.observe_user_text(spanish_text) is True
    assert changed.language == "es"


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
