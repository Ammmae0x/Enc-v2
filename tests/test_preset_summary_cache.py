"""Repeated preset projections avoid parsing identical commands without stale edits."""
from bot.utils import preset_utils as presets


def test_summary_cache_reuses_exact_commands_and_observes_edits(monkeypatch, tmp_path):
    cache = presets._cached_preset_summary
    cache.cache_clear()
    try:
        original = presets._summarize_preset_command
        calls = []

        def counted(raw):
            calls.append(raw)
            return original(raw)

        monkeypatch.setattr(presets, "_summarize_preset_command", counted)
        path = str(tmp_path / "presets.json")
        c1 = 'ffmpeg -i "{}" -c:v libx265 -crf 20 "{}"'
        c2 = c1.replace("20", "25")
        presets.save_preset("test", c1, path=path)
        first = presets.load_presets(path=path)
        assert first["test"]["summary"] == "libx265 | crf=20"
        before = len(calls)
        assert presets.load_presets(path=path) == first
        assert len(calls) == before
        # Same name and length, different command: exact key must change.
        presets.save_preset("test", c2, path=path)
        second = presets.load_presets(path=path)
        assert second["test"]["summary"] == "libx265 | crf=25"
        assert calls.count(c2) == 1
        second["test"]["summary"] = "caller mutation"
        assert presets.load_presets(path=path)["test"]["summary"] == "libx265 | crf=25"
    finally:
        cache.cache_clear()


def test_summary_cache_is_bounded_and_does_not_hold_oversized_commands():
    cache = presets._cached_preset_summary
    cache.cache_clear()
    try:
        for i in range(100):
            presets.summarize_preset_command(f'ffmpeg -i "{{}}" -c:v libx265 -crf {i} "{{}}"')
        assert cache.cache_info().currsize == 64
        before = cache.cache_info()
        oversized = 'ffmpeg -i "{}" -c:v libx265 -crf 28 ' + ' ' * 5000 + '"{}"'
        assert presets.summarize_preset_command(oversized) == "libx265 | crf=28"
        assert cache.cache_info() == before
        assert presets.summarize_preset_command(None) == "(empty)"
    finally:
        cache.cache_clear()
