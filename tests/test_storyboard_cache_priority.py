"""Neutral synthetic payloads protect useful cache entries from placeholders."""
import pytest

from bot.utils import storyboard


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    storyboard.reset_memory()
    monkeypatch.setattr(storyboard, "_cache_limits", lambda: (100, 2))
    yield
    storyboard.reset_memory()


def payload(marker, size=10):
    return b"\xff\xd8" + marker * (size - 4) + b"\xff\xd9"


@pytest.mark.parametrize("constraint", ["items", "bytes"])
def test_fallback_browsing_cannot_evict_supplied_strips(monkeypatch, constraint):
    if constraint == "bytes":
        monkeypatch.setattr(storyboard, "_cache_limits", lambda: (20, 5))
    first, second, missing = (payload(b"A"), payload(b"B"), payload(b"C"))
    assert storyboard.cache_strip("first", first)
    assert storyboard.cache_strip("second", second)
    monkeypatch.setattr(storyboard, "generate_placeholder_strip", lambda _: missing)
    for n in range(10):
        assert storyboard.get_or_render_strip(f"missing-{n}", is_known=lambda _: True) == missing
    assert storyboard.get_cached_strip("first") == first
    assert storyboard.get_cached_strip("second") == second
    assert storyboard.get_cached_strip("missing-9") is None


def test_real_admission_discards_placeholder_before_old_real(monkeypatch):
    first, second, missing = (payload(b"A"), payload(b"B"), payload(b"C"))
    assert storyboard.cache_strip("first", first)
    monkeypatch.setattr(storyboard, "generate_placeholder_strip", lambda _: missing)
    storyboard.get_or_render_strip("missing", is_known=lambda _: True)
    assert storyboard.get_cached_strip("missing") == missing
    assert storyboard.cache_strip("second", second)
    assert storyboard.get_cached_strip("first") == first
    assert storyboard.get_cached_strip("second") == second
    assert storyboard.get_cached_strip("missing") is None


def test_replacing_fallback_promotes_supplied_entry(monkeypatch):
    missing, replacement, another = (payload(b"C"), payload(b"A"), payload(b"B"))
    monkeypatch.setattr(storyboard, "generate_placeholder_strip", lambda _: missing)
    storyboard.get_or_render_strip("first", is_known=lambda _: True)
    assert storyboard.cache_strip("first", replacement)
    assert storyboard.cache_strip("second", another)
    storyboard.get_or_render_strip("missing", is_known=lambda _: True)
    assert storyboard.get_cached_strip("first") == replacement
    assert storyboard.get_cached_strip("second") == another


def test_cache_still_enforces_lowered_memory_budget(monkeypatch):
    assert storyboard.cache_strip("first", payload(b"A"))
    assert storyboard.cache_strip("second", payload(b"B"))
    monkeypatch.setattr(storyboard, "_cache_limits", lambda: (10, 1))
    monkeypatch.setattr(storyboard, "generate_placeholder_strip", lambda _: payload(b"C"))
    storyboard.get_or_render_strip("missing", is_known=lambda _: True)
    assert storyboard.get_cached_strip("first") is None
    assert storyboard.get_cached_strip("second") == payload(b"B")
    assert storyboard.get_cached_strip("missing") is None


def test_supplied_entries_keep_existing_lru_order():
    first, second, third = (payload(b"A"), payload(b"B"), payload(b"C"))
    storyboard.cache_strip("first", first)
    storyboard.cache_strip("second", second)
    storyboard.get_cached_strip("first")
    storyboard.cache_strip("third", third)
    assert storyboard.get_cached_strip("first") == first
    assert storyboard.get_cached_strip("second") is None
    assert storyboard.get_cached_strip("third") == third


def test_fallback_entries_keep_lru_when_no_supplied_entry_is_at_risk(monkeypatch):
    calls = []

    def render(hid):
        calls.append(hid)
        return payload(hid[0].encode())

    monkeypatch.setattr(storyboard, "generate_placeholder_strip", render)
    for hid in ("first", "second", "first", "third"):
        storyboard.get_or_render_strip(hid, is_known=lambda _: True)
    assert calls == ["first", "second", "third"]
    assert storyboard.get_cached_strip("first") == payload(b"f")
    assert storyboard.get_cached_strip("second") is None
    assert storyboard.get_cached_strip("third") == payload(b"t")
