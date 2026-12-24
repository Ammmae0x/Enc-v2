"""Weekly / Monthly Wrapped visual summary report (Pillow PNG + JSON + /wrapped command)."""

from __future__ import annotations

import io
import time
from typing import Any

from PIL import Image, ImageDraw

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

    selected: list[dict[str, Any]] = []
    tz = history_utils.get_display_tz()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if (rec.get("status", "completed") not in ("completed", "success")
                or rec.get("success") is False or rec.get("quarantined")):
            continue
        ts = history_utils.parse_history_timestamp(rec.get("timestamp"), tz=tz)
        if ts is not None and cutoff <= ts <= now:
            selected.append(rec)

    total_in = 0
    total_out = 0
    measured_jobs = 0
    codec_counts: dict[str, int] = {}
    preset_savings: dict[str, list[float]] = {}
    top_saving: dict[str, Any] | None = None
    speed_ratios: list[float] = []

    for rec in selected:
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
            ratio = history_utils._parse_finite_float(timing[0] / timing[1])
            if ratio is not None:
                speed_ratios.append(ratio)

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
        "jobs_count": len(selected),
        "measured_size_jobs": measured_jobs,
        "input_gib": input_gib,
        "output_gib": output_gib,
        "input_gb": input_gib,
        "output_gb": output_gib,
        "saved_bytes": saved_bytes if measured_jobs else None,
        "saved_gib": saved_gib_total,
        "saved_gb": saved_gib_total,
        "saved_pct": round((saved_bytes / total_in) * 100.0, 1) if total_in > 0 else None,
        "avg_speed_x": round(sum(speed_ratios) / len(speed_ratios), 2) if speed_ratios else None,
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

    # Subtle accent header & border cards
    draw.rounded_rectangle([24, 24, W - 24, H - 24], radius=24, fill=(14, 22, 39), outline=(45, 72, 110), width=2)
    draw.rounded_rectangle([48, 46, 210, 82], radius=18, fill=(22, 56, 92))
    draw.text((66, 58), f"ENC-V2 {str(stats.get('period', 'weekly')).upper()}", fill=(125, 211, 252))
    draw.text((48, 98), "Media OS Wrapped", fill=(241, 245, 249))

    # Metric tiles
    tiles = [
        _storage_label(stats),
        ("COMPLETED JOBS", str(stats.get("jobs_count", 0))),
        ("AVG SPEED", f"{stats['avg_speed_x']:.2f}x" if stats.get("avg_speed_x") else "—"),
        (
            "ADAPTIVE ACC",
            f"{stats['adaptive_accuracy_pct']:.1f}%" if stats.get("adaptive_accuracy_pct") is not None else "Off",
        ),
    ]
    tx = 48
    tw = 204
    for title, value in tiles:
        draw.rounded_rectangle([tx, 150, tx + tw, 258], radius=16, fill=(20, 32, 56), outline=(56, 86, 128), width=1)
        draw.text((tx + 18, 170), title, fill=(148, 163, 184))
        draw.text((tx + 18, 206), value[:22], fill=(56, 189, 248))
        tx += tw + 16

    # Top saving & best preset cards
    top = stats.get("top_saving") or {}
    best = stats.get("best_preset") or {}
    draw.rounded_rectangle([48, 286, 468, 404], radius=16, fill=(20, 32, 56))
    draw.text((68, 306), "TOP SAVING VIDEO", fill=(148, 163, 184))
    draw.text((68, 336), str(top.get("name") or "No measured savings")[:48], fill=(241, 245, 249))
    if top:
        top_gib = top.get("saved_gib")
        if top_gib is None:
            top_gib = top.get("saved_gb", 0)
        draw.text((68, 366), f"Saved {top_gib:.2f} GiB ({top.get('saved_pct', 0):.1f}%)", fill=(74, 222, 128))

    draw.rounded_rectangle([492, 286, 912, 404], radius=16, fill=(20, 32, 56))
    draw.text((512, 306), "BEST PRESET", fill=(148, 163, 184))
    draw.text((512, 336), str(best.get("name") or "—")[:42], fill=(241, 245, 249))
    if best:
        draw.text((512, 366), f"{best.get('avg_saved_pct', 0):.1f}% avg across {best.get('jobs', 0)} job(s)", fill=(250, 204, 21))

    # Codec breakdown bar
    codecs = stats.get("codec_breakdown") or {}
    draw.text((48, 428), "CODEC BREAKDOWN", fill=(148, 163, 184))
    codec_line = "  ·  ".join(f"{k}: {v}" for k, v in list(codecs.items())[:6]) or "No codec data"
    draw.text((48, 456), codec_line[:95], fill=(226, 232, 240))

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
