import errno
import json
import os
import re
import stat
from pathlib import Path

import pytest

import core.state as state_module
from core.models import (
    ApprovalToken,
    BiosStatus,
    CanonicalTarget,
    ConfirmationRequest,
    Detection,
    DownloadPlan,
    DownloadRecord,
    DownloadResult,
    ExtractLimits,
    Intent,
    PathSpace,
    ProvenanceRegistry,
    RomCandidate,
    SearchResult,
    SpaceCheck,
)
from core.state import StateStore, is_valid_lexicon_word

FILE_TOKEN_RE = re.compile(r"^lf_[A-Za-z0-9_-]+$")


class FakeClock:
    def __init__(self, value=0.0):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, delta):
        self.value += delta


def _candidate(index, **overrides):
    data = dict(
        identifier=f"item{index}",
        system="snes",
        title=f"Game {index}",
        filename=f"game{index}.sfc",
        url=f"https://archive.org/download/item{index}/game{index}.sfc",
        size_bytes=1024 * index,
        region="USA",
        regions=["USA"],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=None,
        sha1=None,
        downloads=10,
        is_archive=False,
        is_bundle=False,
        format="sfc",
    )
    data.update(overrides)
    return RomCandidate(**data)


def _record(title="Game", timestamp="2026-01-01T00:00:00Z", **overrides):
    slug = title.lower().replace(" ", "_")
    data = dict(
        timestamp=timestamp,
        system="snes",
        title=title,
        filename=f"{slug}.sfc",
        path=f"/userdata/roms/snes/{slug}.sfc",
        size_bytes=1024,
        provider="archive_org",
        source_url=f"https://archive.org/download/item/{slug}.sfc",
        md5="a" * 32,
        files=[f"/userdata/roms/snes/{slug}.sfc"],
        m3u_path=None,
        checksum_verified=True,
    )
    data.update(overrides)
    return DownloadRecord(**data)


def _target(**overrides):
    data = dict(
        url="https://archive.org/download/item/game.sfc",
        system="snes",
        filename="game.sfc",
        size_bytes=2048,
        title="Game",
        source="archive_org",
        candidate_index=1,
    )
    data.update(overrides)
    return CanonicalTarget(**data)


def _plan(target=None, **overrides):
    target = target or _target()
    space = SpaceCheck(
        ok=True,
        same_filesystem=True,
        download_bytes=2048,
        extract_bytes=0,
        reserve_bytes=1024,
        required_bytes=3072,
        free_bytes=10000,
        missing_bytes=0,
        paths=[
            PathSpace(
                label="roms",
                path="/userdata/roms",
                free_bytes=10000,
                required_bytes=3072,
                missing_bytes=0,
                ok=True,
            )
        ],
    )
    bios = BiosStatus(
        system="snes",
        bios_required=False,
        ok=True,
        required=[],
        present=[],
        missing=[],
        warnings=[],
    )
    data = dict(
        target=target,
        system=target.system,
        filename=target.filename,
        dest_dir="/userdata/roms/snes",
        url=target.url,
        size_bytes=target.size_bytes,
        space=space,
        bios=bios,
        expected_md5=None,
        expected_sha1=None,
        warnings=[],
        needs_confirmation=False,
        m3u_path=None,
    )
    data.update(overrides)
    return DownloadPlan(**data)


def test_model_defaults_and_basic_fields():
    candidate = _candidate(1)
    assert candidate.score == 0.0
    result = SearchResult(
        query="game",
        system="snes",
        region=None,
        provider="archive_org",
        candidates=[candidate],
    )
    assert result.total_found is None
    assert result.truncated is False
    assert result.warnings == []
    assert result.created_at == ""
    record = DownloadRecord(
        timestamp="2026-01-01T00:00:00Z",
        system="snes",
        title="Game",
        filename="game.sfc",
        path="/userdata/roms/snes/game.sfc",
        size_bytes=10,
        provider="archive_org",
        source_url="https://archive.org/download/item/game.sfc",
    )
    assert record.md5 is None
    assert record.files == []
    assert record.m3u_path is None
    assert record.checksum_verified is False
    download = DownloadResult(status="done")
    assert download.backend == "urllib"
    assert download.kind == "single"
    assert download.attempts == 0
    assert download.files == []
    assert download.warnings == []
    assert download.status == "done"
    limits = ExtractLimits()
    assert limits.max_entries == 200
    assert limits.max_file_bytes == 1024 ** 3
    assert limits.max_total_bytes == 2 * 1024 ** 3
    assert limits.max_ratio == 100
    assert limits.max_7z_mb == 128
    assert Detection(system=None, confidence=0.0).alternatives == []
    intent = Intent(action="unknown")
    assert intent.title is None and intent.system is None and intent.region is None
    token = ApprovalToken(
        token_id="ap_1",
        fingerprint="fp",
        candidate_index=1,
        url="https://example.com/a",
        system="snes",
        filename="a.sfc",
        size_bytes=1,
        title="A",
        approved_at=1.0,
    )
    assert token.consumed is False
    assert token.mark_consumed() is True
    assert token.consumed is True
    assert token.mark_consumed() is False


def test_download_result_public_dict_excludes_internal_fields():
    plan = _plan()
    result = DownloadResult(
        status="done",
        path="/userdata/roms/snes/game.sfc",
        size_bytes=2048,
        files=["/userdata/roms/snes/game.sfc"],
        m3u_path=None,
        checksum_verified=True,
        warnings=["warn"],
        system="snes",
        plan=plan,
        staging_dir="/tmp/staging",
        kind="game_dir",
    )
    public = result.to_dict()
    assert public["status"] == "done"
    assert public["path"] == "/userdata/roms/snes/game.sfc"
    assert public["files"] == ["/userdata/roms/snes/game.sfc"]
    assert public["warnings"] == ["warn"]
    assert "staging_dir" not in public
    assert "kind" not in public
    assert "plan" not in public


def test_canonical_target_fingerprint_is_deterministic_and_sensitive():
    first = _target()
    second = _target()
    assert len(first.fingerprint) == 64
    assert re.fullmatch(r"[0-9a-f]{64}", first.fingerprint)
    assert first.fingerprint == second.fingerprint
    variant_fields = [
        {"url": "https://archive.org/download/item/other.sfc"},
        {"system": "genesis"},
        {"filename": "other.sfc"},
        {"title": "Other"},
        {"size_bytes": 2049},
        {"md5": "b" * 32},
        {"sha1": "c" * 40},
        {"source": "user_url"},
    ]
    seen = {first.fingerprint}
    for change in variant_fields:
        variant = _target(**change)
        assert variant.fingerprint not in seen
        seen.add(variant.fingerprint)
    explicit = _target(fingerprint="given")
    assert explicit.fingerprint == "given"
    assert _target(md5="d" * 32).fingerprint != _target(sha1="e" * 40).fingerprint


def test_confirmation_request_kinds_and_local_fingerprint():
    plan = _plan(warnings=["large_file"], m3u_path="/userdata/roms/snes/Game.m3u")
    request = plan.confirmation_request()
    assert request.kind == "download"
    assert request.fingerprint == plan.fingerprint
    assert request.fingerprint == plan.target.fingerprint
    assert request.system == "snes"
    assert request.filename == "game.sfc"
    assert request.title == "Game"
    assert request.source == plan.url
    assert request.size_bytes == 2048
    assert request.dest_dir == "/userdata/roms/snes"
    assert request.details["warnings"] == ["large_file"]
    assert request.details["space"]["free_bytes"] == 10000
    assert request.details["bios"]["ok"] is True
    assert request.details["m3u_path"] == "/userdata/roms/snes/Game.m3u"

    local = ConfirmationRequest(
        kind="local_file",
        fingerprint="ignored",
        system="snes",
        filename="local.sfc",
        title="Local",
        source="/tmp/local.sfc",
        size_bytes=512,
        dest_dir="/userdata/roms/snes",
    )
    assert local.fingerprint != "ignored"
    assert re.fullmatch(r"[0-9a-f]{64}", local.fingerprint)
    same = ConfirmationRequest(
        kind="local_file",
        fingerprint="anything",
        system="snes",
        filename="local.sfc",
        title="Different title is not in the local fingerprint",
        source="/tmp/local.sfc",
        size_bytes=512,
    )
    assert same.fingerprint == local.fingerprint
    for change in (
        {"system": "genesis"},
        {"filename": "other.sfc"},
        {"source": "/tmp/other.sfc"},
        {"size_bytes": 513},
    ):
        data = dict(
            kind="local_file",
            fingerprint="",
            system="snes",
            filename="local.sfc",
            title="Local",
            source="/tmp/local.sfc",
            size_bytes=512,
        )
        data.update(change)
        assert ConfirmationRequest(**data).fingerprint != local.fingerprint
    created = ConfirmationRequest.for_local_file(
        system="snes",
        filename="local.sfc",
        title="Local",
        source="/tmp/local.sfc",
        size_bytes=512,
    )
    assert created.fingerprint == local.fingerprint
    with pytest.raises(ValueError):
        ConfirmationRequest(
            kind="other",
            fingerprint="fp",
            system="snes",
            filename="a",
            title="A",
            source="x",
            size_bytes=1,
        )


def test_provenance_pending_candidates_are_bounded_and_copied():
    registry = ProvenanceRegistry("session-1", max_candidates=3)
    candidates = [_candidate(index) for index in range(1, 6)]
    registry.set_candidates("mario", "snes", candidates)
    pending = registry.get_pending()
    assert [item.identifier for item in pending] == ["item1", "item2", "item3"]
    assert registry.pending_query == "mario"
    assert registry.pending_system == "snes"
    assert registry.pending_provider == "archive_org"
    assert registry.pending_truncated is True
    pending.pop()
    assert len(registry.get_pending()) == 3

    default_registry = ProvenanceRegistry("session-2")
    default_registry.set_candidates(
        "game", None, [_candidate(index) for index in range(1, 61)]
    )
    assert len(default_registry.get_pending()) == 50
    assert default_registry.pending_truncated is True
    default_registry.clear_pending()
    assert default_registry.get_pending() == []
    assert default_registry.pending_query is None
    assert default_registry.pending_system is None


def test_provenance_user_urls_are_tracked_per_turn():
    registry = ProvenanceRegistry("session-1")
    text = (
        "Try https://example.com/a.zip and http://example.com/b?x=1, "
        "repeat https://example.com/a.zip."
    )
    extracted = registry.register_user_input("turn-1", text)
    assert extracted == [
        "https://example.com/a.zip",
        "http://example.com/b?x=1",
    ]
    assert registry.get_user_urls("turn-1") == extracted
    assert registry.get_user_urls("turn-2") == []
    registry.register_user_urls(
        "turn-1",
        [
            "https://example.com/c",
            "not-a-url",
            "ftp://example.com/x",
            "https://example.com/a.zip",
        ],
    )
    urls = registry.get_user_urls("turn-1")
    assert urls == [
        "https://example.com/a.zip",
        "http://example.com/b?x=1",
        "https://example.com/c",
    ]
    urls.append("https://example.com/mutated")
    assert "https://example.com/mutated" not in registry.get_user_urls("turn-1")
    registry.register_user_input("turn-2", "https://example.com/two")
    registry.clear_turn("turn-1")
    assert registry.get_user_urls("turn-1") == []
    assert registry.get_user_urls("turn-2") == ["https://example.com/two"]


def test_provenance_local_file_tokens_lifecycle(tmp_path):
    clock = FakeClock(1000)
    registry = ProvenanceRegistry(
        "session-1", clock=clock, local_file_ttl_s=10
    )
    game = tmp_path / "game.zip"
    game.write_bytes(b"abc")
    directory = tmp_path / "dir"
    directory.mkdir()
    link = tmp_path / "link.zip"
    try:
        os.symlink(game, link)
        symlink_supported = True
    except OSError:
        symlink_supported = False

    token = registry.register_local_file(game, "turn-1")
    assert token is not None
    assert FILE_TOKEN_RE.match(token)
    assert registry.register_local_file(tmp_path / "missing.zip", "turn-1") is None
    assert registry.register_local_file(directory, "turn-1") is None
    if symlink_supported:
        assert registry.register_local_file(link, "turn-1") is None

    entries = registry.local_files("turn-1")
    assert len(entries) == 1
    entry = entries[0]
    assert entry.file_token == token
    assert entry.path == str(game)
    assert entry.filename == "game.zip"
    assert entry.size_bytes == 3
    assert entry.session_id == "session-1"
    assert entry.turn_id == "turn-1"
    assert entry.issued_at == 1000.0
    assert entry.expires_at == 1010.0
    assert entry.used is False
    assert registry.local_files("turn-2") == []

    assert registry.consume_file_token(token, "other-session") is None
    assert registry.local_files("turn-1")[0].used is False
    consumed = registry.consume_file_token(token, "session-1")
    assert consumed is entry
    assert consumed.used is True
    assert registry.consume_file_token(token, "session-1") is None
    assert registry.local_files("turn-1") == []

    expiring = registry.register_local_file(game, "turn-2")
    assert expiring is not None
    clock.advance(9)
    assert len(registry.local_files("turn-2")) == 1
    assert registry.consume_file_token(expiring, "session-1", now=1009) is not None
    assert registry.consume_file_token(expiring, "session-1", now=1011) is None

    late = registry.register_local_file(game, "turn-3")
    clock.advance(10)
    assert registry.local_files("turn-3") == []
    assert registry.consume_file_token(late, "session-1") is None

    cleared = registry.register_local_file(game, "turn-4")
    assert cleared is not None
    registry.clear_turn("turn-4")
    assert registry.local_files("turn-4") == []
    assert registry.consume_file_token(cleared, "session-1") is None


def test_provenance_approvals_are_single_use_and_local_requests_use_empty_url():
    clock = FakeClock(2000)
    registry = ProvenanceRegistry("session-1", clock=clock)
    target = _target()
    token = registry.issue_approval(target)
    assert token.fingerprint == target.fingerprint
    assert token.candidate_index == 1
    assert token.url == target.url
    assert token.system == target.system
    assert token.filename == target.filename
    assert token.size_bytes == target.size_bytes
    assert token.title == target.title
    assert token.approved_at == 2000.0
    assert token.consumed is False
    assert registry.get_approval(target.fingerprint) is token
    assert registry.consume_approval(token.token_id) is True
    assert registry.consume_approval(token.token_id) is False
    assert registry.get_approval(target.fingerprint) is None

    second = registry.issue_approval(target)
    assert second.token_id != token.token_id
    assert registry.get_approval(target.fingerprint) is second
    assert second.mark_consumed() is True
    assert registry.get_approval(target.fingerprint) is None
    assert registry.consume_approval(second.token_id) is False
    assert registry.consume_approval("unknown-token") is False

    local = ConfirmationRequest(
        kind="local_file",
        fingerprint="",
        system="snes",
        filename="local.sfc",
        title="Local",
        source="/tmp/local.sfc",
        size_bytes=512,
    )
    local_token = registry.issue_approval(local)
    assert local_token.fingerprint == local.fingerprint
    assert local_token.candidate_index is None
    assert local_token.url == ""
    assert local_token.system == "snes"
    assert local_token.filename == "local.sfc"
    assert registry.get_approval(local.fingerprint) is local_token


def test_provenance_rejections_clear_turn_and_reset():
    clock = FakeClock(10)
    registry = ProvenanceRegistry("session-1", clock=clock)
    target = _target()
    registry.reject(target.fingerprint, "turn-1")
    assert registry.is_rejected(target.fingerprint, "turn-1") is True
    assert registry.is_rejected(target.fingerprint, "turn-2") is False
    assert registry.is_rejected("other", "turn-1") is False
    registry.clear_turn("turn-1")
    assert registry.is_rejected(target.fingerprint, "turn-1") is False

    registry.set_candidates("game", "snes", [_candidate(1)])
    registry.register_user_input("turn-1", "https://example.com/a.zip")
    registry.reject(target.fingerprint, "turn-1")
    token = registry.issue_approval(target)
    registry.reset()
    assert registry.get_pending() == []
    assert registry.pending_query is None
    assert registry.get_user_urls("turn-1") == []
    assert registry.get_approval(target.fingerprint) is None
    assert registry.is_rejected(target.fingerprint, "turn-1") is False
    assert registry.consume_approval(token.token_id) is False
    assert registry.local_files("turn-1") == []


def test_provenance_registry_never_writes_to_disk(tmp_path, monkeypatch):
    game = tmp_path / "game.zip"
    game.write_bytes(b"data")
    monkeypatch.chdir(tmp_path)

    def fail_replace(*args, **kwargs):
        raise AssertionError("registry must not replace files")

    monkeypatch.setattr(os, "replace", fail_replace)
    registry = ProvenanceRegistry("session-1")
    registry.set_candidates("game", "snes", [_candidate(1)])
    registry.register_user_input("turn-1", "https://example.com/game.zip")
    token = registry.register_local_file(game, "turn-1")
    target = _target()
    approval = registry.issue_approval(target)
    registry.reject(target.fingerprint, "turn-1")
    registry.consume_approval(approval.token_id)
    assert token is not None
    assert registry.consume_file_token(token, "session-1") is not None
    registry.clear_turn("turn-1")
    registry.reset()
    assert list(tmp_path.iterdir()) == [game]


def test_state_store_does_not_create_directories_until_first_write(tmp_path):
    state_dir = tmp_path / "missing" / "nested" / "state"
    store = StateStore(state_dir)
    assert store.load_history() == []
    assert store.load_user_lexicon() == []
    assert store.warnings == []
    assert not state_dir.exists()

    other_dir = tmp_path / "other" / "state"
    lexicon_store = StateStore(other_dir)
    lexicon_store.add_user_words(["Mario"])
    assert other_dir.is_dir()
    assert lexicon_store.lexicon_path.exists()

    store.append_download(_record())
    assert state_dir.is_dir()
    assert store.history_path.exists()
    assert store.load_history()[0].title == "Game"


def test_history_roundtrip_and_json_format(tmp_path):
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    record = _record(
        title="Caf\u00e9 Racer",
        timestamp="2026-12-21T10:00:00Z",
        files=["/userdata/roms/snes/cafe.cue", "/userdata/roms/snes/cafe.bin"],
        m3u_path="/userdata/roms/snes/Cafe.m3u",
    )
    store.append_download(record)
    loaded = store.load_history()
    assert loaded == [record]
    raw = store.history_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"Caf\xc3\xa9" in raw
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema_version"] == 1
    assert len(payload["records"]) == 1
    assert payload["records"][0]["title"] == "Caf\u00e9 Racer"
    assert payload["records"][0]["files"] == record.files


def test_history_fifo_trim_with_limit(tmp_path):
    store = StateStore(tmp_path / "state", history_limit=2)
    for title in ("One", "Two", "Three"):
        store.append_download(_record(title=title, timestamp=f"t-{title}"))
    loaded = store.load_history()
    assert [item.title for item in loaded] == ["Two", "Three"]
    payload = json.loads(store.history_path.read_text(encoding="utf-8"))
    assert [item["title"] for item in payload["records"]] == ["Two", "Three"]
    store.append_download(_record(title="Four", timestamp="t-Four"))
    assert [item.title for item in store.load_history()] == ["Three", "Four"]
    zero = StateStore(tmp_path / "zero", history_limit=0)
    zero.append_download(_record())
    assert zero.load_history() == []
    assert json.loads(zero.history_path.read_text(encoding="utf-8"))[
        "records"
    ] == []


def test_lexicon_roundtrip_folding_validation_and_counts(tmp_path):
    clock = FakeClock(100)
    store = StateStore(tmp_path / "state", clock=clock)
    assert is_valid_lexicon_word("Mario") is True
    assert is_valid_lexicon_word("Caf\u00e9") is True
    assert is_valid_lexicon_word("Player1") is True
    for invalid in (
        "a",
        "1234",
        "1game",
        "bad_token",
        "two words",
        "bad!",
        "x" * 25,
        "only_digits_here",
        "",
        None,
        123,
    ):
        assert is_valid_lexicon_word(invalid) is False

    store.add_user_words(
        ["Mario", "mario", "Caf\u00e9", "cafe", "x", "1234", "bad_token", "bad!"]
    )
    clock.advance(5)
    store.add_user_words({"Peach": 2, "mario": 1})
    entries = store.load_user_lexicon()
    by_word = {entry["word"]: entry for entry in entries}
    assert by_word["Mario"]["count"] == 3
    assert by_word["Mario"]["last_seen"] == 105
    assert by_word["Caf\u00e9"]["count"] == 2
    assert by_word["Caf\u00e9"]["last_seen"] == 100
    assert by_word["Peach"]["count"] == 2
    assert by_word["Peach"]["last_seen"] == 105
    assert "mario" not in by_word
    assert "cafe" not in by_word
    assert all(is_valid_lexicon_word(entry["word"]) for entry in entries)
    assert set(by_word) == {"Mario", "Caf\u00e9", "Peach"}
    raw = store.lexicon_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema_version"] == 1
    assert set(payload["words"][0]) == {"word", "count", "last_seen"}
    entries[0]["count"] = 999
    assert all(entry["count"] != 999 for entry in store.load_user_lexicon())


def test_lexicon_excludes_release_tags_and_system_names(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "keywords.json").write_text(
        json.dumps({"schema_version": 1, "release_tags": ["USA", "Beta"]}),
        encoding="utf-8",
    )
    (data_dir / "systems.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "systems": [
                    {
                        "name": "snes",
                        "aliases": ["Super Nintendo", "super nes"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(state_module, "DATA_DIR", data_dir)
    store = StateStore(tmp_path / "state")
    store.add_user_words(["Mario", "usa", "Beta", "snes", "Super", "Peach"])
    words = {entry["word"] for entry in store.load_user_lexicon()}
    assert {"Mario", "Peach"} <= words
    assert "usa" not in words
    assert "Beta" not in words
    assert "snes" not in words

    monkeypatch.setattr(state_module, "DATA_DIR", tmp_path / "absent-data")
    tolerant = StateStore(tmp_path / "tolerant")
    tolerant.add_user_words(["Mario", "usa"])
    assert {entry["word"] for entry in tolerant.load_user_lexicon()} == {
        "Mario",
        "usa",
    }
    assert tolerant.warnings == []


def test_lexicon_deterministic_eviction_order(tmp_path):
    clock = FakeClock(10)
    store = StateStore(tmp_path / "state", lexicon_limit=3, clock=clock)
    store.add_user_words({"alpha": 2})
    clock.value = 20
    store.add_user_words({"bravo": 1})
    clock.value = 30
    store.add_user_words({"charlie": 1})
    clock.value = 40
    store.add_user_words({"delta": 1})
    entries = store.load_user_lexicon()
    assert [entry["word"] for entry in entries] == ["alpha", "delta", "charlie"]
    assert "bravo" not in {entry["word"] for entry in entries}

    tie_clock = FakeClock(50)
    tie_store = StateStore(
        tmp_path / "tie", lexicon_limit=2, clock=tie_clock
    )
    tie_store.add_user_words({"charlie": 1, "bravo": 1, "alpha": 1})
    assert [entry["word"] for entry in tie_store.load_user_lexicon()] == [
        "alpha",
        "bravo",
    ]
    zero = StateStore(tmp_path / "zero", lexicon_limit=0)
    zero.add_user_words(["Mario"])
    assert zero.load_user_lexicon() == []


def test_lexicon_limit_trims_loaded_file(tmp_path):
    store = StateStore(tmp_path / "state", lexicon_limit=2)
    payload = {
        "schema_version": 1,
        "words": [
            {"word": "alpha", "count": 1, "last_seen": 10},
            {"word": "bravo", "count": 5, "last_seen": 10},
            {"word": "charlie", "count": 2, "last_seen": 10},
        ],
    }
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "user_lexicon.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    entries = store.load_user_lexicon()
    assert [entry["word"] for entry in entries] == ["bravo", "charlie"]


def test_atomic_write_calls_fsync_and_leaves_no_temp_files(tmp_path, monkeypatch):
    calls = []
    real_fsync = os.fsync

    def recording_fsync(fd):
        mode = os.fstat(fd).st_mode
        calls.append(stat.S_ISDIR(mode))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(_record())
    assert any(calls) is True
    assert any(is_dir is False for is_dir in calls)
    assert any(is_dir is True for is_dir in calls)
    assert sorted(path.name for path in state_dir.iterdir()) == ["history.json"]

    calls.clear()
    store.add_user_words(["Mario"])
    assert any(is_dir is True for is_dir in calls)
    assert sorted(path.name for path in state_dir.iterdir()) == [
        "history.json",
        "user_lexicon.json",
    ]
    assert not list(state_dir.glob(".state.*.tmp"))


@pytest.mark.parametrize("error_number", [errno.EINVAL, errno.ENOTSUP, errno.EPERM])
def test_directory_fsync_errors_are_tolerated(tmp_path, monkeypatch, error_number):
    real_fsync = os.fsync

    def failing_directory_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(error_number, "directory fsync not supported")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", failing_directory_fsync)
    store = StateStore(tmp_path / "state")
    store.append_download(_record())
    store.add_user_words(["Mario"])
    assert len(store.load_history()) == 1
    assert [entry["word"] for entry in store.load_user_lexicon()] == ["Mario"]
    assert not list((tmp_path / "state").glob(".state.*.tmp"))


def test_all_fsync_calls_tolerate_unsupported_error(tmp_path, monkeypatch):
    def unsupported_fsync(fd):
        raise OSError(errno.EINVAL, "fsync unsupported")

    monkeypatch.setattr(os, "fsync", unsupported_fsync)
    store = StateStore(tmp_path / "state")
    store.append_download(_record())
    store.add_user_words(["Mario"])
    assert len(store.load_history()) == 1
    assert [entry["word"] for entry in store.load_user_lexicon()] == ["Mario"]


def test_replace_failure_preserves_previous_history_and_lexicon(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    first = _record(title="First", timestamp="t1")
    store.append_download(first)
    old_history = store.history_path.read_bytes()

    real_replace = os.replace

    def failing_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        store.append_download(_record(title="Second", timestamp="t2"))
    assert store.history_path.read_bytes() == old_history
    assert not list(state_dir.glob(".state.*.tmp"))
    assert [item.title for item in store.load_history()] == ["First"]

    monkeypatch.setattr(os, "replace", real_replace)
    store.add_user_words(["Mario"])
    old_lexicon = store.lexicon_path.read_bytes()
    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        store.add_user_words(["Peach"])
    assert store.lexicon_path.read_bytes() == old_lexicon
    assert not list(state_dir.glob(".state.*.tmp"))
    assert [entry["word"] for entry in store.load_user_lexicon()] == ["Mario"]
    monkeypatch.setattr(os, "replace", real_replace)


def test_read_only_never_creates_renames_or_writes(tmp_path):
    missing_dir = tmp_path / "ro-missing" / "state"
    read_only = StateStore(missing_dir, read_only=True)
    assert read_only.load_history() == []
    assert read_only.load_user_lexicon() == []
    read_only.append_download(_record())
    read_only.add_user_words(["Mario"])
    assert not missing_dir.exists()

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    corrupt_history = b"{not valid json"
    (existing_dir / "history.json").write_bytes(corrupt_history)
    corrupt_lexicon = b'{"schema_version": 1, "words": "bad"}'
    (existing_dir / "user_lexicon.json").write_bytes(corrupt_lexicon)
    read_only_existing = StateStore(existing_dir, read_only=True)
    assert read_only_existing.load_history() == []
    assert read_only_existing.load_user_lexicon() == []
    assert (existing_dir / "history.json").read_bytes() == corrupt_history
    assert (existing_dir / "user_lexicon.json").read_bytes() == corrupt_lexicon
    assert not list(existing_dir.glob("*.corrupt-*"))
    assert not list(existing_dir.glob(".state.*.tmp"))
    assert len(read_only_existing.warnings) >= 2

    writable = StateStore(tmp_path / "valid")
    writable.append_download(_record(title="Keep", timestamp="t"))
    writable.add_user_words(["Mario"])
    history_bytes = writable.history_path.read_bytes()
    lexicon_bytes = writable.lexicon_path.read_bytes()
    valid_ro = StateStore(tmp_path / "valid", read_only=True)
    assert [item.title for item in valid_ro.load_history()] == ["Keep"]
    assert [entry["word"] for entry in valid_ro.load_user_lexicon()] == ["Mario"]
    valid_ro.append_download(_record(title="Drop", timestamp="t2"))
    valid_ro.add_user_words(["Peach"])
    assert writable.history_path.read_bytes() == history_bytes
    assert writable.lexicon_path.read_bytes() == lexicon_bytes
    assert [item.title for item in valid_ro.load_history()] == ["Keep"]


def test_read_only_oversized_file_is_not_renamed(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    raw = json.dumps({"schema_version": 1, "records": []}).encode("utf-8")
    (state_dir / "history.json").write_bytes(raw)
    store = StateStore(state_dir, read_only=True, max_file_bytes=8)
    assert store.load_history() == []
    assert (state_dir / "history.json").read_bytes() == raw
    assert not list(state_dir.glob("*.corrupt-*"))
    assert store.warnings


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json",
        b"[]",
        b'{"records": []}',
        b'{"schema_version": 2, "records": []}',
        b'{"schema_version": "1", "records": []}',
        b'{"schema_version": true, "records": []}',
        b'{"schema_version": 1, "records": {}}',
        b'{"schema_version": 1, "records": [{"timestamp": "t"}]}',
        b'{"schema_version": 1, "records": [{"timestamp": 1, "system": "snes", "title": "G", "filename": "g.sfc", "path": "/p", "size_bytes": -1, "provider": "p", "source_url": "u"}]}',
        b'{"schema_version": 1, "records": [{"timestamp": 1, "system": "snes", "title": "G", "filename": "g.sfc", "path": "/p", "size_bytes": 1, "provider": "p", "source_url": "u", "files": "not-a-list"}]}',
        b'{"schema_version": 1, "records": [], "schema_version": 1}',
        b'\xef\xbb\xbf{"schema_version": 1, "records": []}',
        b'{"schema_version": 1, "records": [\xff]}',
    ],
)
def test_invalid_history_files_are_quarantined(tmp_path, raw):
    clock = FakeClock(1000)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    history = state_dir / "history.json"
    history.write_bytes(raw)
    store = StateStore(state_dir, clock=clock)
    assert store.load_history() == []
    assert not history.exists()
    quarantines = list(state_dir.glob("history.json.corrupt-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == raw
    assert store.warnings


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json",
        b"[]",
        b'{"words": []}',
        b'{"schema_version": 2, "words": []}',
        b'{"schema_version": 1, "words": {}}',
        b'{"schema_version": 1, "words": [{"word": "Mario", "count": 0, "last_seen": 1}]}',
        b'{"schema_version": 1, "words": [{"word": "Mario", "count": 1}]}',
        b'{"schema_version": 1, "words": [{"word": "", "count": 1, "last_seen": 1}]}',
        b'{"schema_version": 1, "words": [{"word": "Mario", "count": true, "last_seen": 1}]}',
        b'{"schema_version": 1, "words": [{"word": "Mario", "count": 1, "last_seen": "1"}]}',
        b'{"schema_version": 1, "words": [], "words": []}',
    ],
)
def test_invalid_lexicon_files_are_quarantined(tmp_path, raw):
    clock = FakeClock(1000)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lexicon = state_dir / "user_lexicon.json"
    lexicon.write_bytes(raw)
    store = StateStore(state_dir, clock=clock)
    assert store.load_user_lexicon() == []
    assert not lexicon.exists()
    quarantines = list(state_dir.glob("user_lexicon.json.corrupt-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == raw
    assert store.warnings


def test_quarantine_does_not_overwrite_existing_files(tmp_path):
    clock = FakeClock(777)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    existing = state_dir / "history.json.corrupt-777"
    existing.write_bytes(b"older quarantine")
    history = state_dir / "history.json"
    history.write_bytes(b"corrupt one")
    store = StateStore(state_dir, clock=clock)
    assert store.load_history() == []
    assert existing.read_bytes() == b"older quarantine"
    second = state_dir / "history.json.corrupt-777-1"
    assert second.read_bytes() == b"corrupt one"
    history.write_bytes(b"corrupt two")
    assert store.load_history() == []
    third = state_dir / "history.json.corrupt-777-2"
    assert third.read_bytes() == b"corrupt two"
    assert existing.read_bytes() == b"older quarantine"
    assert second.read_bytes() == b"corrupt one"


def test_future_schema_is_quarantined_without_losing_content(tmp_path):
    clock = FakeClock(42)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    future_payload = {"schema_version": 99, "records": [{"future": True}], "extra": 1}
    raw = json.dumps(future_payload).encode("utf-8")
    history = state_dir / "history.json"
    history.write_bytes(raw)
    store = StateStore(state_dir, clock=clock)
    assert store.load_history() == []
    quarantine = state_dir / "history.json.corrupt-42"
    assert quarantine.read_bytes() == raw
    assert not history.exists()
    store.append_download(_record(title="New", timestamp="t"))
    assert quarantine.read_bytes() == raw
    assert [item.title for item in store.load_history()] == ["New"]
    assert json.loads(quarantine.read_text(encoding="utf-8")) == future_payload


def test_oversized_history_is_quarantined_without_parsing(tmp_path, monkeypatch):
    clock = FakeClock(55)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    raw = json.dumps(
        {"schema_version": 1, "records": [], "padding": "x" * 200}
    ).encode("utf-8")
    history = state_dir / "history.json"
    history.write_bytes(raw)
    store = StateStore(state_dir, clock=clock, max_file_bytes=64)

    def fail_loads(*args, **kwargs):
        raise AssertionError("oversized file must not be parsed")

    monkeypatch.setattr(state_module.json, "loads", fail_loads)
    assert store.load_history() == []
    quarantine = state_dir / "history.json.corrupt-55"
    assert quarantine.read_bytes() == raw
    assert not history.exists()
    assert store.warnings


def test_oversized_lexicon_is_quarantined(tmp_path):
    clock = FakeClock(66)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    raw = json.dumps(
        {
            "schema_version": 1,
            "words": [{"word": "Mario", "count": 1, "last_seen": 1}],
        }
    ).encode("utf-8")
    lexicon = state_dir / "user_lexicon.json"
    lexicon.write_bytes(raw)
    store = StateStore(state_dir, clock=clock, max_file_bytes=16)
    assert store.load_user_lexicon() == []
    quarantine = state_dir / "user_lexicon.json.corrupt-66"
    assert quarantine.read_bytes() == raw
    assert not lexicon.exists()


def test_append_after_corrupt_history_starts_fresh(tmp_path):
    clock = FakeClock(88)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "history.json").write_text("{broken", encoding="utf-8")
    store = StateStore(state_dir, clock=clock)
    store.append_download(_record(title="Fresh", timestamp="t"))
    assert [item.title for item in store.load_history()] == ["Fresh"]
    quarantines = list(state_dir.glob("history.json.corrupt-88*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_text(encoding="utf-8") == "{broken"


def test_clear_history_empties_file_and_keeps_valid_empty_schema(tmp_path):
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(_record(title="One", timestamp="t1"))
    store.append_download(_record(title="Two", timestamp="t2"))
    store.clear_history()
    assert store.load_history() == []
    assert json.loads(store.history_path.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "records": [],
    }
    assert not list(state_dir.glob(".state.*.tmp"))
    reloaded = StateStore(state_dir)
    assert reloaded.load_history() == []
    assert reloaded.warnings == []


def test_clear_history_and_clear_lexicon_are_independent(tmp_path):
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(_record(title="One", timestamp="t1"))
    store.append_download(_record(title="Two", timestamp="t2"))
    store.add_user_words(["Mario", "Peach"])

    store.clear_lexicon()
    assert store.load_user_lexicon() == []
    assert json.loads(store.lexicon_path.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "words": [],
    }
    assert [item.title for item in store.load_history()] == ["One", "Two"]
    reloaded_lexicon = StateStore(state_dir)
    assert reloaded_lexicon.load_user_lexicon() == []
    assert reloaded_lexicon.warnings == []

    store.clear_history()
    assert store.load_history() == []
    assert json.loads(store.history_path.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "records": [],
    }
    reloaded_history = StateStore(state_dir)
    assert reloaded_history.load_history() == []
    assert reloaded_history.warnings == []
    assert reloaded_history.load_user_lexicon() == []


def test_delete_history_entry_uses_newest_first_order_and_leaves_rom_files(tmp_path):
    roms = tmp_path / "roms"
    roms.mkdir()
    paths = {}
    for title in ("Mario", "Zelda", "Metroid"):
        rom = roms / f"{title.lower()}.sfc"
        rom.write_bytes(f"rom-{title}".encode("ascii"))
        paths[title] = rom

    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    for offset, title in enumerate(("Mario", "Zelda", "Metroid"), start=1):
        store.append_download(
            _record(
                title=title,
                timestamp=f"t{offset}",
                path=str(paths[title]),
                files=[str(paths[title])],
            )
        )
    assert [item.title for item in reversed(store.load_history())] == [
        "Metroid",
        "Zelda",
        "Mario",
    ]

    assert store.delete_history_entry(1) is True
    assert [item.title for item in store.load_history()] == ["Mario", "Metroid"]
    payload = json.loads(store.history_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert [item["title"] for item in payload["records"]] == ["Mario", "Metroid"]
    for title, rom in paths.items():
        assert rom.read_bytes() == f"rom-{title}".encode("ascii")

    assert store.delete_history_entry(0) is True
    assert [item.title for item in store.load_history()] == ["Mario"]
    assert store.delete_history_entry(0) is True
    assert store.load_history() == []
    assert json.loads(store.history_path.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "records": [],
    }
    assert not list(state_dir.glob(".state.*.tmp"))
    for title, rom in paths.items():
        assert rom.read_bytes() == f"rom-{title}".encode("ascii")


def test_delete_history_entry_rejects_out_of_range_index_without_writing(tmp_path):
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(_record(title="One", timestamp="t1"))
    store.append_download(_record(title="Two", timestamp="t2"))
    original = store.history_path.read_bytes()
    for index in (-1, 2, 3, 99, True):
        assert store.delete_history_entry(index) is False
    assert store.history_path.read_bytes() == original
    assert [item.title for item in store.load_history()] == ["One", "Two"]
    assert not list(state_dir.glob(".state.*.tmp"))


def test_delete_history_entry_leaves_lexicon_file_untouched(tmp_path):
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(_record(title="One", timestamp="t1"))
    store.append_download(_record(title="Two", timestamp="t2"))
    store.add_user_words(["Mario"])
    lexicon_bytes = store.lexicon_path.read_bytes()

    assert store.delete_history_entry(0) is True
    assert [item.title for item in store.load_history()] == ["One"]
    assert store.lexicon_path.read_bytes() == lexicon_bytes
    assert [entry["word"] for entry in store.load_user_lexicon()] == ["Mario"]
    assert not list(state_dir.glob(".state.*.tmp"))


@pytest.mark.parametrize(
    "raw, max_file_bytes",
    [
        (b"{not valid json", 1024),
        (b'{"schema_version": 1, "records": "bad"}', 1024),
        (b"\xff\xfe", 1024),
        (b'{"schema_version": 1, "records": [], "padding": "' + b"x" * 64 + b'"}', 32),
    ],
)
def test_delete_history_entry_leaves_corrupt_history_untouched(
    tmp_path, raw, max_file_bytes
):
    clock = FakeClock(1000)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    history = state_dir / "history.json"
    history.write_bytes(raw)
    store = StateStore(state_dir, clock=clock, max_file_bytes=max_file_bytes)

    assert store.delete_history_entry(0) is False
    assert history.read_bytes() == raw
    assert not list(state_dir.glob("history.json.corrupt-*"))
    assert not list(state_dir.glob(".state.*.tmp"))
    assert store.warnings == []


def test_clear_methods_on_missing_files_are_noops_without_creating_directories(tmp_path):
    missing_dir = tmp_path / "missing" / "nested" / "state"
    store = StateStore(missing_dir)
    store.clear_history()
    store.clear_lexicon()
    assert store.delete_history_entry(0) is False
    assert not missing_dir.exists()
    assert store.warnings == []

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    existing_store = StateStore(existing_dir)
    existing_store.clear_history()
    existing_store.clear_lexicon()
    assert existing_store.delete_history_entry(0) is False
    assert list(existing_dir.iterdir()) == []
    assert existing_store.warnings == []


def test_read_only_refuses_clear_and_delete_without_side_effects(tmp_path):
    missing_dir = tmp_path / "missing-ro" / "state"
    read_only_missing = StateStore(missing_dir, read_only=True)
    read_only_missing.clear_history()
    read_only_missing.clear_lexicon()
    assert read_only_missing.delete_history_entry(0) is False
    assert not missing_dir.exists()

    state_dir = tmp_path / "state"
    writable = StateStore(state_dir)
    writable.append_download(_record(title="One", timestamp="t1"))
    writable.append_download(_record(title="Two", timestamp="t2"))
    writable.add_user_words(["Mario"])
    history_bytes = writable.history_path.read_bytes()
    lexicon_bytes = writable.lexicon_path.read_bytes()

    read_only = StateStore(state_dir, read_only=True)
    read_only.clear_history()
    read_only.clear_lexicon()
    assert read_only.delete_history_entry(0) is False
    assert writable.history_path.read_bytes() == history_bytes
    assert writable.lexicon_path.read_bytes() == lexicon_bytes
    assert [item.title for item in read_only.load_history()] == ["One", "Two"]
    assert [entry["word"] for entry in read_only.load_user_lexicon()] == ["Mario"]
    assert not list(state_dir.glob(".state.*.tmp"))
    assert not list(state_dir.glob("*.corrupt-*"))
