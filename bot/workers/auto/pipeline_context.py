from __future__ import annotations

import copy
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from bot.utils.bot_utils import (
    hbs,
)
from bot.utils.ui_utils import expandable_quote, html_escape


def _utf16_len(text: str) -> int:
    return len((text or "").encode("utf-16-le")) // 2


def build_encode_stats_html(
    display_name: str,
    org_s: int,
    out_s: int,
    per: str,
    phase_lines: list[str],
    *,
    max_utf16: int = 4096,
    source_url: str | None = None,
) -> str:
    """Build the completion card, optionally reserving room for a safe clickable source link."""
    from bot.utils.result_source_link import safe_public_result_url

    if (safe_url := safe_public_result_url(source_url)) is not None:
        link = f'\n\n🔗 <a href="{html_escape(safe_url, quote=True)}">Source Link</a>'
        remaining = max_utf16 - _utf16_len(link)
        if remaining >= 256:
            body = build_encode_stats_html(display_name, org_s, out_s, per, phase_lines, max_utf16=remaining)
            if body and _utf16_len(body + link) <= max_utf16:
                return body + link
    safe_name = str(display_name or "output")
    header = (
        f"<b>✅ Encode Complete</b>\n"
        f"<code>{html_escape(safe_name)}</code>\n\n"
        f"<b>📦 Original:</b> <code>{html_escape(hbs(org_s))}</code> → "
        f"<b>Encoded:</b> <code>{html_escape(hbs(out_s))}</code> (<code>{html_escape(per)}</code> saved)\n"
    )
    if _utf16_len(header) > max_utf16 - 64 and len(safe_name) > 80:
        lo, hi = 1, len(safe_name)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand_hdr = (
                f"<b>✅ Encode Complete</b>\n"
                f"<code>{html_escape(safe_name[:mid] + '…')}</code>\n\n"
                f"<b>📦 Original:</b> <code>{html_escape(hbs(org_s))}</code> → "
                f"<b>Encoded:</b> <code>{html_escape(hbs(out_s))}</code> (<code>{html_escape(per)}</code> saved)\n"
            )
            if _utf16_len(cand_hdr) <= max_utf16 - 256:
                lo = mid
            else:
                hi = mid - 1
        header = (
            f"<b>✅ Encode Complete</b>\n"
            f"<code>{html_escape(safe_name[:lo] + '…')}</code>\n\n"
            f"<b>📦 Original:</b> <code>{html_escape(hbs(org_s))}</code> → "
            f"<b>Encoded:</b> <code>{html_escape(hbs(out_s))}</code> (<code>{html_escape(per)}</code> saved)\n"
        )

    lines = [str(x) for x in (phase_lines or ()) if x is not None and str(x) != ""]
    candidate = f"{header}{expandable_quote(lines)}"
    if _utf16_len(candidate) <= max_utf16:
        return candidate

    trimmed_lines = list(lines)
    while len(trimmed_lines) > 1:
        trimmed_lines.pop()
        cand = f"{header}{expandable_quote(trimmed_lines + ['… (truncated)'])}"
        if _utf16_len(cand) <= max_utf16:
            return cand

    raw_body = "\n".join(lines).strip()
    if not raw_body:
        return header[:max_utf16]
    lo, hi = 0, len(raw_body)
    best = header
    while lo <= hi:
        mid = (lo + hi) // 2
        suffix = "…" if mid < len(raw_body) else ""
        snippet = (raw_body[:mid].rstrip() + suffix) if mid > 0 else "…"
        cand = f"{header}{expandable_quote(snippet)}"
        if _utf16_len(cand) <= max_utf16:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    if _utf16_len(best) <= max_utf16:
        return best
    return header if _utf16_len(header) <= max_utf16 else ""


def _freeze_job_val(job_val: Any) -> Any:
    """Create a deep-copied, message-handle-free snapshot of a queue entry for failed-job recording."""
    if not isinstance(job_val, (list, tuple)) or len(job_val) < 3:
        return None
    try:
        u_msg = job_val[1]
        u_id = u_msg[0] if isinstance(u_msg, (list, tuple)) and u_msg else None
        return (job_val[0], (u_id, None), copy.deepcopy(job_val[2]))
    except Exception:
        return None


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if raw is None:
        return None
    try:
        return MappingProxyType(copy.deepcopy(dict(raw)))
    except Exception:
        return MappingProxyType(dict(raw))


@dataclass(frozen=True, slots=True, weakref_slot=True)
class UploadJobContext:
    """Immutable snapshot of a validated encoded output handed off from Stage 2 to Stage 3."""

    queue_id: Any
    chat_id: Any
    target_chat_id: Any
    target_c_id: Any
    enc_id: str
    name: str
    fname: str
    out: str
    dl_to_clean: str | None = None
    dl_client: Any = None
    used_prefetch: bool = False
    thumb_path: str | None = None
    src_uri: str | None = None
    org_size: int = 0
    out_size: int = 0
    meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    job_val: Any = None
    message: Any = None
    msg_p: Any = None
    msg_t: Any = None
    op: Any = None
    sender_id: Any = None
    sender_id_num: int = 777000
    log_enc_id: str | None = None
    caption: str = ""
    caption_template: str = ""
    caption_context: Mapping[str, Any] | None = None
    caption_parse_mode: str | None = None
    spoiler: bool = False
    src_meta: Mapping[str, Any] | None = None
    sminfo: str | None = None
    input_duration: float = 0.0
    encode_s: float = 0.0
    etime: str = "0s"
    dl_s: float = 0.0
    dtime: str = "0s"
    mux_msg: str = ""
    pass_idx: int = 0
    param_file: str = "ffmpeg.txt"
    pending_files: tuple[str, ...] = ("ffmpeg.txt",)
    remaining_jobs: int = 1
    template_hash: str = ""
    nani: str = ""
    checkpoint_stage: str = "ENCODED"
    resumed_stage: str | None = None
    ckpt_uploaded_targets: frozenset[str] = field(default_factory=frozenset)
    upload_targets: tuple[str, ...] = ("telegram",)
    log_channel: Any = 0
    fchannel: Any = 0
    fbanner: bool = False
    fsticker: Any = None
    fcodec: Any = None
    v: Any = None
    f: Any = None
    n: Any = None
    ani: Any = True
    rlsgrp: str | None = None
    select: Any = None
    cached_dl: bool = False
    quiet_mode: bool = False
    job_preset_name: str | None = None
    target_size_note: str | None = None
    watermark_note: str | None = None
    hdr_note: str | None = None
    vfr_guard_note: str | None = None
    container_guard_note: str | None = None
    size_guard_note: str | None = None
    autocrop_note: str | None = None
    hardsub_note: str | None = None
    loudnorm_note: str | None = None
    smart_audio_note: str | None = None
    acrf_note: str | None = None
    track_policy_note: str | None = None
    autorule_note: str | None = None
    smart_remuxed: bool = False
    smart_remux_note: str = ""
    hw_fallback_used: bool = False
    oom_fallback_used: bool = False
    dup_info: Mapping[str, Any] | None = None
    rec_height: int = 0
    rec_uid: str = ""
    avg_fps: float = 0.0
    lineage: Mapping[str, Any] | None = None
    out_profile: Mapping[str, Any] | None = None
    cancel_token: str | None = None

    variant_fp: str | None = None
    video_cover_override: str | None = None
    video_settings: dict | None = None
    delivery_chat_override: bool = False
    visual_restore_note: str | None = None
    quality_below_threshold: bool = False
    content_category: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "meta", _freeze_mapping(self.meta) or MappingProxyType({}))
        object.__setattr__(self, "src_meta", _freeze_mapping(self.src_meta))
        object.__setattr__(self, "caption_context", _freeze_mapping(self.caption_context))
        object.__setattr__(self, "dup_info", _freeze_mapping(self.dup_info))
        object.__setattr__(self, "out_profile", _freeze_mapping(self.out_profile))
        object.__setattr__(self, "lineage", _freeze_mapping(self.lineage))
        object.__setattr__(self, "job_val", _freeze_job_val(self.job_val))
        if self.cancel_token is None:
            tok = f"s3:{self.enc_id}:{uuid.uuid4().hex[:6]}" if self.msg_p is None else self.enc_id
            object.__setattr__(self, "cancel_token", tok)
        object.__setattr__(
            self,
            "upload_targets",
            tuple(str(t).strip().lower() for t in (self.upload_targets or ("telegram",)) if t),
        )
        object.__setattr__(
            self,
            "ckpt_uploaded_targets",
            frozenset(str(t).strip().lower() for t in (self.ckpt_uploaded_targets or ()) if t),
        )
        object.__setattr__(
            self,
            "pending_files",
            tuple(self.pending_files) if self.pending_files else (self.param_file,),
        )
