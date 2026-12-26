"""Weekly / Monthly Wrapped visual summary report (Pillow PNG + JSON + /wrapped command)."""

from __future__ import annotations

import io
import math
import time
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from bot.utils import adaptive_brain, history_utils


def is_enabled(state: Any = None) -> bool:
    if state is None:
        from bot.config import _bot, conf

        # Live settings are stored on _bot. Only fall back to the startup
        # configuration until the runtime flag has been initialized.
        return bool(getattr(_bot, "wrapped_report_enabled", getattr(conf, "wrapped_report_enabled", False)))
    return bool(getattr(state, "wrapped_report_enabled", False))


def _window_seconds(period: str) -> tuple[str, float]:
    norm = str(period or "weekly").strip().lower()
    if norm in ("monthly", "month", "30d"):
        return "monthly", 30.0 * 86400.0
    return "weekly", 7.0 * 86400.0


def build_wrapped_stats(
    period: str = "weekly",
    *,
    records: list[dict[str, Any]] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute shareable summary stats from bounded history snapshot."""
    label, span = _window_seconds(period)
    now = float(time.time() if now_ts is None else now_ts)
    cutoff = now - span
    if records is None:
        snap = history_utils.dashboard_history_snapshot()
        records = list(snap.get("records") or [])

    jobs_count = 0
    total_in = 0
    total_out = 0
    measured_jobs = 0
    codec_counts: dict[str, int] = {}
    preset_savings: dict[str, list[float]] = {}
    top_saving: dict[str, Any] | None = None
    media_total = encode_total = 0.0
    tz = history_utils.get_display_tz()

    for rec in records:
        if not isinstance(rec, dict):
            continue
        if (rec.get("status", "completed") not in ("completed", "success")
                or rec.get("success") is False or rec.get("quarantined")):
            continue
        ts = history_utils.parse_history_timestamp(rec.get("timestamp"), tz=tz)
        if ts is None or not cutoff <= ts <= now:
            continue
        jobs_count += 1
        in_b = history_utils._coerce_nonneg_int(rec.get("input_bytes")) if not isinstance(rec.get("input_bytes"), bool) else 0
        out_b = history_utils._coerce_nonneg_int(rec.get("output_bytes")) if not isinstance(rec.get("output_bytes"), bool) else 0
        if in_b > 0 and out_b > 0:
            total_in += in_b
            total_out += out_b
            measured_jobs += 1
            saved_b = in_b - out_b
            saved_pct = (saved_b / in_b) * 100.0
            if saved_b > 0 and (top_saving is None or saved_b > top_saving["saved_bytes"]):
                saved_gib = round(saved_b / (1024**3), 2)
                top_saving = {
                    "name": str(rec.get("name") or "media")[:64],
                    "saved_bytes": saved_b,
                    "saved_gib": saved_gib,
                    "saved_gb": saved_gib,
                    "saved_pct": round(saved_pct, 1),
                }
            pre = str(rec.get("preset") or "default").lower()
            preset_savings.setdefault(pre, []).append(saved_pct)
        codec = str(rec.get("codec") or "unknown").lower()
        codec_counts[codec] = codec_counts.get(codec, 0) + 1
        timing = history_utils._encode_timing(rec)
        if timing:
            media_total += timing[0]
            encode_total += timing[1]

    # Same throughput definition as History analytics: media seconds per
    # encode second, excluding remux and failed/unmeasured jobs.
    avg_speed = None
    if encode_total and math.isfinite(media_total) and math.isfinite(encode_total):
        avg_speed = history_utils._parse_finite_float(media_total / encode_total)

    saved_bytes = total_in - total_out
    best_preset = None
    if preset_savings:
        best_preset_key = max(
            preset_savings, key=lambda k: sum(preset_savings[k]) / len(preset_savings[k])
        )
        vals = preset_savings[best_preset_key]
        best_preset = {
            "name": best_preset_key,
            "avg_saved_pct": round(sum(vals) / len(vals), 1),
            "jobs": len(vals),
        }

    cal = adaptive_brain.calibration_snapshot()
    input_gib = round(total_in / (1024**3), 2)
    output_gib = round(total_out / (1024**3), 2)
    saved_gib_total = round(saved_bytes / (1024**3), 2) if measured_jobs else None
    return {
        "enabled": is_enabled(),
        "period": label,
        "generated_at": round(now, 1),
        "jobs_count": jobs_count,
        "measured_size_jobs": measured_jobs,
        "input_gib": input_gib,
        "output_gib": output_gib,
        "input_gb": input_gib,
        "output_gb": output_gib,
        "saved_bytes": saved_bytes if measured_jobs else None,
        "saved_gib": saved_gib_total,
        "saved_gb": saved_gib_total,
        "saved_pct": round((saved_bytes / total_in) * 100.0, 1) if total_in > 0 else None,
        "avg_speed_x": round(avg_speed, 2) if avg_speed is not None else None,
        "top_saving": top_saving,
        "best_preset": best_preset,
        "codec_breakdown": dict(sorted(codec_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "adaptive_accuracy_pct": cal.get("accuracy_pct"),
    }


def _storage_label(stats: dict[str, Any]) -> tuple[str, str]:
    gib = stats.get("saved_gib")
    if gib is None:
        gib = stats.get("saved_gb")
    pct = stats.get("saved_pct")
    if gib is None or pct is None:
        return "STORAGE CHANGE", "—"
    signed = stats.get("saved_bytes")
    grew = signed < 0 if signed is not None else pct < 0
    return ("STORAGE GROWTH" if grew else "STORAGE SAVED",
            f"{abs(gib):.2f} GiB ({abs(pct):.1f}%)")


def render_wrapped_card_png(stats: dict[str, Any]) -> bytes:
    """Render a crisp 960x540 PNG Wrapped summary card using Pillow (zero extra deps)."""
    W, H = 960, 540
    img = Image.new("RGB", (W, H), (9, 14, 26))
    draw = ImageDraw.Draw(img)

    # Fit by measured pixel width, rather than character count. The card is
    # often scaled to a phone's width, so the bundled scalable font matters.
    fonts = {}

    def fitted(x, y, value, width, size, fill, minimum=14):
        raw = str(value)
        text = " ".join(raw[:256].split())
        if len(raw) > 256:
            text += "…"

        def font_at(points):
            if points not in fonts:
                fonts[points] = ImageFont.load_default(size=points)
            return fonts[points]

        font = font_at(size)
        while draw.textlength(text, font=font) > width and size > minimum:
            size -= 1
            font = font_at(size)
        if draw.textlength(text, font=font) > width:
            text = text.rstrip("…")
            while text and draw.textlength(text + "…", font=font) > width:
                text = text[:-1]
            text = text + "…"
        draw.text((x, y), text, font=font, fill=fill)

    ink = (241, 245, 249)
    muted = (148, 163, 184)
    accent = (56, 189, 248)

    draw.rounded_rectangle([24, 24, W - 24, H - 24], radius=24, fill=(14, 22, 39), outline=(45, 72, 110), width=2)
    draw.rounded_rectangle([48, 46, 246, 82], radius=18, fill=(22, 56, 92))
    fitted(66, 53, f"ENC-V2 {str(stats.get('period', 'weekly')).upper()}", 162, 18, (125, 211, 252))
    fitted(48, 91, "Media OS Wrapped", 864, 32, ink)

    storage_title, storage_value = _storage_label(stats)
    amount, separator, percentage = storage_value.partition(" (")
    storage_detail = "(" + percentage if separator else ""
    storage_color = (251, 146, 60) if storage_title == "STORAGE GROWTH" else (74, 222, 128)
    speed = stats.get("avg_speed_x")
    accuracy = stats.get("adaptive_accuracy_pct")
    tiles = [
        (storage_title, amount, storage_detail, storage_color),
        ("COMPLETED JOBS", str(stats.get("jobs_count", 0)), "", accent),
        ("AVG SPEED", f"{speed:.2f}x" if speed is not None else "—", "", accent),
        ("ADAPTIVE ACC", f"{accuracy:.1f}%" if accuracy is not None else "Off", "", accent),
    ]
    tx = 48
    tw = 204
    for title, value, detail, color in tiles:
        draw.rounded_rectangle([tx, 150, tx + tw, 258], radius=16, fill=(20, 32, 56), outline=(56, 86, 128), width=1)
        fitted(tx + 18, 164, title, tw - 36, 17, muted)
        fitted(tx + 18, 190 if detail else 199, value, tw - 36, 28, color)
        if detail:
            fitted(tx + 18, 226, detail, tw - 36, 17, color)
        tx += tw + 16

    top = stats.get("top_saving") or {}
    best = stats.get("best_preset") or {}
    draw.rounded_rectangle([48, 278, 468, 410], radius=16, fill=(20, 32, 56))
    fitted(68, 291, "TOP SAVING VIDEO", 380, 18, muted)
    fitted(68, 322, top.get("name") or "No measured savings", 380, 22, ink, minimum=18)
    if top:
        top_gib = top.get("saved_gib")
        if top_gib is None:
            top_gib = top.get("saved_gb", 0)
        fitted(68, 365, f"Saved {top_gib:.2f} GiB ({top.get('saved_pct', 0):.1f}%)", 380, 18, (74, 222, 128))

    draw.rounded_rectangle([492, 278, 912, 410], radius=16, fill=(20, 32, 56))
    fitted(512, 291, "BEST PRESET", 380, 18, muted)
    fitted(512, 322, best.get("name") or "—", 380, 22, ink, minimum=18)
    if best:
        fitted(512, 365, f"{best.get('avg_saved_pct', 0):.1f}% avg across {best.get('jobs', 0)} job(s)", 380, 18, (250, 204, 21))

    codecs = stats.get("codec_breakdown") or {}
    fitted(48, 432, "CODEC BREAKDOWN", 864, 18, muted)
    codec_line = "  ·  ".join(f"{k}: {v}" for k, v in list(codecs.items())[:6]) or "No codec data"
    fitted(48, 462, codec_line, 864, 20, ink)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


async def wrapped_cmd(event, args, client=None):
    """Owner-only /wrapped [weekly|monthly] command sending the PNG summary card."""
    import asyncio

    from bot.utils.msg_utils import user_is_owner

    if not user_is_owner(event.sender_id):
        return
    if not is_enabled():
        return await event.reply(
            "Wrapped reports are disabled. Enable `wrapped_report_enabled` in /settings first."
        )
    period = (args or "weekly").strip().lower()
    stats = await asyncio.to_thread(build_wrapped_stats, period)
    png = await asyncio.to_thread(render_wrapped_card_png, stats)
    bio = io.BytesIO(png)
    bio.name = f"enc-v2-wrapped-{stats['period']}.png"
    label, amount = _storage_label(stats)
    caption = (
        f"Enc-v2 {stats['period'].title()} Wrapped\n"
        f"Jobs: {stats['jobs_count']} · {label.title()}: {amount}"
    )
    if stats.get("best_preset"):
        caption += f"\nBest preset: {stats['best_preset']['name']} ({stats['best_preset']['avg_saved_pct']:.1f}%)"
    if client is not None and hasattr(client, "send_photo"):
        return await client.send_photo(event.chat_id, bio, caption=caption)
    return await event.reply(caption)
