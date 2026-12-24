"""The compact Wrapped card keeps real values visible on a narrow dashboard."""
from io import BytesIO

from PIL import Image, ImageDraw

from bot.utils import wrapped_report


def test_wrapped_card_text_readability_and_bounds(monkeypatch):
    calls = []
    original = ImageDraw.ImageDraw.text

    def capture(draw, xy, text, *args, **kwargs):
        font = kwargs.get("font")
        box = draw.textbbox(xy, text, font=font)
        calls.append((str(text), box, getattr(font, "size", 10)))
        return original(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    report = {
        "period": "monthly", "jobs_count": 12345, "saved_gib": 1234.56,
        "saved_bytes": 1234, "saved_pct": 86.4, "avg_speed_x": 0.0,
        "adaptive_accuracy_pct": 99.4,
        "top_saving": {"name": "W" * 64, "saved_gib": 123.45, "saved_pct": 87.6},
        "best_preset": {"name": "W" * 64, "avg_saved_pct": 78.9, "jobs": 12345},
        "codec_breakdown": {"hevc": 10000, "av1": 1500, "h264": 800, "vp9": 45},
    }
    with Image.open(BytesIO(wrapped_report.render_wrapped_card_png(report))) as image:
        assert image.size == (960, 540)
    assert any(text == "Media OS Wrapped" and size >= 28 for text, _, size in calls)
    assert any(text == "12345" and size >= 24 for text, _, size in calls)
    assert any(text == "0.00x" for text, _, _ in calls)
    assert any("1234.56" in text for text, _, _ in calls)
    assert any("86.4%" in text for text, _, _ in calls)
    for text, (left, top, right, bottom), size in calls:
        assert left >= 24 and right <= 936 and top >= 24 and bottom <= 516
        assert size >= 14, text
        if "W" in text and text.startswith("WWW"):
            assert right <= (448 if left < 480 else 892)
            assert text.endswith("…")
