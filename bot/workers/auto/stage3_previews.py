"""Shared Stage 3 post-upload preview orchestration (gallery, auto-sample, contact sheet).

Used identically by both inline delivery (`transcode_post.py`) and the overlapped
background Stage 3 worker (`pipeline.py`) so RAM gating, multi-path page-cache
eviction, low-RAM degraded gallery fallback, cancellation ownership, and
observability/timeline recording cannot drift.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from bot import LOGS
from bot.config import _bot, conf
from bot.utils.file_io import file_io
from bot.utils.os_utils import safe_join_under

STAGE3_GALLERY_NORMAL_COUNT = 10
STAGE3_GALLERY_DEGRADED_COUNT = 6
STAGE3_SHARED_POOL_MAX_WAIT_S = 10.0
STAGE3_GALLERY_RETRY_MAX_WAIT_S = 8.0


def _collect_ready_prefetch_paths() -> tuple[str, ...]:
    """Return paths of completed background prefetch files (best-effort, non-blocking)."""
    try:
        from bot.workers.downloaders.dl_helpers import prefetch_manager

        paths: list[str] = []
        for _, info in prefetch_manager.ready_snapshot():
            if isinstance(info, dict):
                ready_p = info.get("ready_path")
                if ready_p:
                    paths.append(str(ready_p))
        return tuple(paths)
    except Exception as exc:  # noqa: BLE001
        LOGS.debug("[stage3_previews] Ready prefetch path scan skipped: %s", exc)
        return ()


async def _record_gallery_timeline_outcome(
    timeline_job_id: str | None, outcome: str
) -> None:
    """Record Stage 3 gallery outcome in job_timeline when enabled (zero-overhead when off)."""
    if not timeline_job_id or not outcome:
        return
    try:
        from bot.utils import job_timeline

        if job_timeline.is_enabled():
            await asyncio.to_thread(
                job_timeline.record_event,
                str(timeline_job_id),
                "gallery",
                detail=outcome,
                meta={"gallery_outcome": outcome},
                # Gallery runs after the confirmed delivery write. Save its
                # receipt now, rather than relying on a future job/shutdown.
                persist=True,
            )
    except Exception as exc:  # noqa: BLE001
        LOGS.debug("[job_timeline] gallery outcome hook skipped: %s", exc)


async def run_stage3_post_previews(
    *,
    tag: str,
    out_path: str | None,
    dl_path: str | None,
    name: str,
    fname: str,
    target_chat_id: Any,
    target_c_id: Any,
    sender_id_num: int,
    up: Any,
    op: Any,
    log_channel: Any,
    quiet_mode: bool,
    has_spoiler: bool,
    content_category: str | None,
    input_duration: float,
    out_profile: dict[str, Any] | None,
    timeline_job_id: str | None,
    file_exists_fn: Callable[[str], bool],
    s_remove_fn: Callable[..., Any],
    probe_media_details_fn: Callable[..., Awaitable[Any]],
    tg_gate_obj: Any,
    gather_post_work_fn: Callable[..., Awaitable[Any]],
    run_post_tasks_fn: Callable[..., Awaitable[Any]],
    fetch_dl_mi: Callable[[], Awaitable[Any]] | None = None,
) -> dict[str, Any] | None:
    """Run Stage 3 screenshot gallery, optional auto-sample, and contact sheet safely."""
    if quiet_mode:
        LOGS.info("[%s] Stage 3 screenshots skipped: reason=quiet_mode", tag)
        await _record_gallery_timeline_outcome(timeline_job_id, "skipped:quiet_mode")
        return out_profile

    if not out_path or not await file_io(file_exists_fn, out_path):
        LOGS.warning("[%s] Stage 3 screenshots skipped: reason=missing_output", tag)
        await _record_gallery_timeline_outcome(
            timeline_job_id, "skipped:missing_output"
        )
        return out_profile

    from bot.utils.preview_sources import resolve_preview_sources
    from bot.utils.telemetry import (
        Stage3CacheAdvice,
        should_serialize_stage3,
        wait_for_stage3_ram_gate,
    )

    want_preview = bool(getattr(_bot, "auto_preview_clip", False))
    want_sample = bool(getattr(_bot, "auto_sample", conf.AUTO_SAMPLE))
    want_sheet = bool(getattr(_bot, "auto_sheet", getattr(conf, "AUTO_SHEET", False)))
    if out_profile is None:
        try:
            from bot.utils.media_profile import probe_media_profile

            out_profile = await asyncio.wait_for(
                probe_media_profile(out_path, timeout=20.0), timeout=25.0
            )
        except Exception as exc:  # noqa: BLE001
            LOGS.debug(
                "[%s] Output profile probe skipped before previews: %s", tag, exc
            )
            out_profile = None

    preview_sources = await resolve_preview_sources(
        _bot, dl_path, out_path, want_sheet=want_sheet
    )

    serialize_s3 = should_serialize_stage3()
    cache_advice = Stage3CacheAdvice(
        out_path,
        paths=(
            out_path,
            dl_path,
            preview_sources.screenshot_path,
            *_collect_ready_prefetch_paths(),
        ),
    )

    shared_pool_dir: str | None = None
    shared_pool_frames: list[tuple[float, str]] = []
    gallery_outcome: str | None = None
    gallery_deferred = False

    async def _run_gallery(*, low_memory: bool = False) -> None:
        nonlocal gallery_outcome
        ss_items: list[tuple[float, str]] = []
        gal_owned_dir: str | None = None
        try:
            from bot.utils.screenshot_utils import (
                format_timestamp,
                generate_screenshots,
                overlay_timestamp_badge,
            )
            from bot.workers.uploaders.gallery import (
                copy_gallery_to_log,
                upload_screenshot_gallery,
            )

            if shared_pool_frames:
                n_pool = len(shared_pool_frames)
                pick_count = min(STAGE3_GALLERY_NORMAL_COUNT, n_pool)
                if pick_count == n_pool:
                    chosen = list(shared_pool_frames)
                else:
                    chosen = [
                        shared_pool_frames[
                            round(i * (n_pool - 1) / max(1, pick_count - 1))
                        ]
                        for i in range(pick_count)
                    ]
                gal_owned_dir = safe_join_under("temp", f"gal_{uuid.uuid4().hex[:10]}")
                await file_io(os.makedirs, gal_owned_dir, exist_ok=True)
                dur_ref = preview_sources.screenshot_duration(
                    out_profile, input_duration
                )
                gal_sem = asyncio.Semaphore(1 if (low_memory or serialize_s3) else 2)

                async def _prep_gal_frame(idx: int, ts_v: float, src_p: str):
                    async with gal_sem:
                        dst_p = os.path.join(gal_owned_dir, f"screenshot_{idx:03d}.jpg")
                        await file_io(shutil.copy2, src_p, dst_p)
                        ts_str = format_timestamp(ts_v, dur_ref or ts_v)
                        await file_io(
                            overlay_timestamp_badge, dst_p, ts_str, title=name
                        )
                        return (ts_v, dst_p)

                ss_items = list(
                    await gather_post_work_fn(
                        *(
                            _prep_gal_frame(i, t, p)
                            for i, (t, p) in enumerate(chosen, start=1)
                        )
                    )
                )
            else:
                target_count = (
                    STAGE3_GALLERY_DEGRADED_COUNT
                    if low_memory
                    else STAGE3_GALLERY_NORMAL_COUNT
                )
                LOGS.info(
                    "[%s] Generating %d screenshots (low_memory=%s)",
                    tag,
                    target_count,
                    low_memory,
                )
                ss_items = await generate_screenshots(
                    video_path=preview_sources.screenshot_path,
                    title=name,
                    count=target_count,
                    low_memory=low_memory,
                )

            if not ss_items:
                LOGS.warning(
                    "[%s] Stage 3 screenshots failed: reason=empty_extraction low_memory=%s",
                    tag,
                    low_memory,
                )
                gallery_outcome = "failed:empty_extraction"
                return

            gallery_reply_id = up.id if hasattr(up, "id") else None
            gallery_res = await upload_screenshot_gallery(
                chat_id=target_chat_id,
                screenshot_items=ss_items,
                reply_to_message_id=gallery_reply_id,
                title=name,
                **({"screenshot_dir": gal_owned_dir} if gal_owned_dir else {}),
                **({"has_spoiler": True} if has_spoiler else {}),
                **({"content_category": "nsfw"} if content_category == "nsfw" else {}),
            )
            if gallery_res:
                gallery_outcome = "degraded" if low_memory else "sent"
                if low_memory:
                    LOGS.info(
                        "[%s] Stage 3 screenshots sent in low-RAM degraded mode (frames=%d)",
                        tag,
                        len(ss_items),
                    )
                if log_channel and op:
                    await copy_gallery_to_log(
                        gallery_res, log_channel, source_chat_id=target_chat_id
                    )
            else:
                LOGS.warning(
                    "[%s] Stage 3 screenshots failed: reason=upload_failed low_memory=%s frames=%d",
                    tag,
                    low_memory,
                    len(ss_items),
                )
                gallery_outcome = "failed:upload_failed"
        except Exception as exc:  # noqa: BLE001
            LOGS.error("[%s] Screenshot gallery stage failed: %s", tag, exc)
            gallery_outcome = "failed:exception"
        finally:
            if gal_owned_dir:
                await file_io(s_remove_fn, gal_owned_dir, folders=True)
            elif ss_items:
                try:
                    from bot.utils.screenshot_utils import cleanup_screenshots

                    cleanup_screenshots(ss_items)
                except Exception as cln_exc:  # noqa: BLE001
                    LOGS.debug("[%s] Screenshot cleanup warning: %s", tag, cln_exc)

    async def _run_auto_sample() -> None:
        sample_dir: str | None = None
        try:
            from bot.utils.sample_utils import (
                _visual_sampling_interval,
                build_auto_sample_options,
                format_auto_sample_caption,
                generate_sample_montage,
                get_effective_auto_sample_min_duration,
            )
            from bot.workers.uploaders.upload import Uploader as _SampleUploader

            valid_out_profile = (
                out_profile
                if isinstance(out_profile, dict)
                and float(out_profile.get("duration") or 0.0) > 0.0
                else None
            )
            meta_d = valid_out_profile or await asyncio.wait_for(
                probe_media_details_fn(out_path, timeout=20.0), timeout=25.0
            )
            dur = (
                _visual_sampling_interval(meta_d)[1]
                if isinstance(meta_d, dict)
                else None
            )
            min_dur = get_effective_auto_sample_min_duration()
            s_opts, plan = build_auto_sample_options(
                dur,
                getattr(
                    conf, "AUTO_SAMPLE_ARGS", "-res 480 -q 32 -preset superfast -fps 24"
                ),
                min_duration=min_dur,
            )
            if s_opts is None or plan is None:
                dur_s = f"{float(dur):.1f}s" if dur is not None else "unknown"
                LOGS.info("[AutoSample] Skipped: duration %s < min %ss", dur_s, min_dur)
                return

            sample_dir = safe_join_under("temp", f"sample_{uuid.uuid4().hex[:10]}")
            sample_path, s_segs, _ = await asyncio.wait_for(
                generate_sample_montage(
                    out_path,
                    sample_dir,
                    s_opts,
                    output_name=fname,
                    prefetched_meta=meta_d,
                ),
                timeout=180.0,
            )
            num_c, clip_s = plan
            s_cap = format_auto_sample_caption(
                fname,
                dur,
                len(s_segs) or num_c,
                clip_s,
                segments=s_segs,
            )
            s_up = _SampleUploader(
                sender_id_num, f"as:{target_c_id}:{getattr(up, 'id', 0)}"
            )
            s_msg = await asyncio.wait_for(
                s_up.start(
                    target_chat_id,
                    sample_path,
                    None,
                    None,
                    s_cap,
                    up,
                    force_video=True,
                    has_spoiler=has_spoiler,
                ),
                timeout=180.0,
            )
            if s_msg and log_channel and op and hasattr(s_msg, "copy"):
                await tg_gate_obj.execute(
                    s_msg.copy,
                    chat_id=log_channel,
                    priority=tg_gate_obj.PRIORITY_NORMAL,
                    max_retries=2,
                )
        except TimeoutError:
            LOGS.warning(
                "[AutoSample] Timed out generating/uploading highlights (non-fatal)"
            )
        except asyncio.CancelledError:
            LOGS.info("[AutoSample] Cancelled (non-fatal)")
            cur = asyncio.current_task()
            if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                raise
        except Exception as as_exc:  # noqa: BLE001
            LOGS.error("[AutoSample] Stage failed (non-fatal): %s", as_exc)
        finally:
            if sample_dir:
                await file_io(s_remove_fn, sample_dir, folders=True)

    async def _run_auto_sheet() -> None:
        sheet_dir: str | None = None
        try:
            from bot.utils.sheet_utils import (
                SheetOptions,
                format_sheet_caption,
                generate_contact_sheet,
                upload_contact_sheet,
            )

            sheet_opts = SheetOptions(rows=4, cols=4, as_doc=False)
            sheet_dir = safe_join_under("temp", f"sheet_{uuid.uuid4().hex[:10]}")
            valid_sheet_meta = preview_sources.sheet_metadata(out_profile)
            sheet_path, smeta = await asyncio.wait_for(
                generate_contact_sheet(
                    preview_sources.sheet_path,
                    sheet_dir,
                    sheet_opts,
                    display_name=fname,
                    prefetched_meta=valid_sheet_meta,
                    prefetched_frames=shared_pool_frames or None,
                ),
                timeout=120.0,
            )
            sh_cap = format_sheet_caption(
                fname,
                sheet_opts,
                smeta,
                **({"content_category": "nsfw"} if content_category == "nsfw" else {}),
            )
            sh_msg = await asyncio.wait_for(
                upload_contact_sheet(
                    target_chat_id,
                    sheet_path,
                    sh_cap,
                    reply_to_msg=up,
                    as_doc=False,
                    has_spoiler=has_spoiler,
                ),
                timeout=60.0,
            )
            if sh_msg and log_channel and op and hasattr(sh_msg, "copy"):
                await tg_gate_obj.execute(
                    sh_msg.copy,
                    chat_id=log_channel,
                    priority=tg_gate_obj.PRIORITY_NORMAL,
                    max_retries=2,
                )
        except TimeoutError:
            LOGS.warning(
                "[AutoSheet] Timed out generating/uploading contact sheet (non-fatal)"
            )
        except asyncio.CancelledError:
            LOGS.info("[AutoSheet] Cancelled (non-fatal)")
            cur = asyncio.current_task()
            if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                raise
        except Exception as sh_exc:  # noqa: BLE001
            LOGS.error("[AutoSheet] Stage failed (non-fatal): %s", sh_exc)
        finally:
            if sheet_dir:
                await file_io(s_remove_fn, sheet_dir, folders=True)

    try:
        if want_sheet and preview_sources.can_share_frames:
            if await wait_for_stage3_ram_gate(
                "shared_frame_pool",
                max_wait_s=STAGE3_SHARED_POOL_MAX_WAIT_S,
                cache_advice=cache_advice,
            ):
                # The gallery and sheet can only reuse frames from the same source.
                try:
                    from bot.utils.screenshot_utils import generate_screenshots
                    from bot.utils.sheet_utils import get_sheet_frame_semaphore

                    shared_pool_dir = safe_join_under(
                        "temp", f"fpool_{uuid.uuid4().hex[:10]}"
                    )
                    await file_io(os.makedirs, shared_pool_dir, exist_ok=True)
                    async with get_sheet_frame_semaphore():
                        shared_pool_frames = await asyncio.wait_for(
                            generate_screenshots(
                                video_path=preview_sources.screenshot_path,
                                title=name,
                                count=16,
                                work_dir=shared_pool_dir,
                                overlay_timestamps=False,
                            ),
                            timeout=90.0,
                        )
                except Exception as pool_exc:  # noqa: BLE001
                    LOGS.warning("[%s] Shared frame pool skipped: %s", tag, pool_exc)
                    shared_pool_frames = []
            if not shared_pool_frames:
                # Never let a deferred or failed shared_frame_pool block gallery cache eviction.
                cache_advice.reset()

        async def _gated_gallery() -> None:
            nonlocal gallery_deferred
            if shared_pool_frames:
                await _run_gallery(low_memory=False)
                return
            gate_res = await wait_for_stage3_ram_gate(
                "gallery",
                cache_advice=cache_advice,
                allow_degraded=True,
            )
            if gate_res:
                await _run_gallery(low_memory=(gate_res == "degraded"))
            else:
                gallery_deferred = True

        async def _gated_sample() -> None:
            # Preserve recovery opportunities for a deferred gallery or later sheet.
            if serialize_s3 and not gallery_deferred and not want_sheet:
                from bot.utils.sample_utils import skip_known_short_auto_sample

                if skip_known_short_auto_sample(
                    out_profile,
                    getattr(
                        conf,
                        "AUTO_SAMPLE_ARGS",
                        "-res 480 -q 32 -preset superfast -fps 24",
                    ),
                ):
                    return
            if await wait_for_stage3_ram_gate("auto_sample", cache_advice=cache_advice):
                await _run_auto_sample()

        async def _gated_sheet() -> None:
            if shared_pool_frames or await wait_for_stage3_ram_gate(
                "auto_sheet", cache_advice=cache_advice
            ):
                await _run_auto_sheet()

        # Prioritize gallery ahead of optional auto_sample and auto_sheet.
        post_tasks: list[Callable[[], Awaitable[Any]]] = [_gated_gallery]
        if want_sample:
            post_tasks.append(_gated_sample)
        if want_sheet:
            post_tasks.append(_gated_sheet)
        if fetch_dl_mi is not None:
            post_tasks.append(fetch_dl_mi)
        await run_post_tasks_fn(post_tasks, serialize_s3 or should_serialize_stage3())

        if want_preview and up:
            from bot import pyro
            from bot.utils.highlight_preview import highlight_preview, send_highlight

            try:
                async with highlight_preview(out_path, profile=out_profile) as clip:
                    await asyncio.wait_for(
                        send_highlight(pyro, target_chat_id, clip, getattr(up, "id", None), spoiler=has_spoiler),
                        timeout=60,
                    )
            except Exception:
                LOGS.info("[AutoPreview] Highlight preview unavailable.")

        if gallery_deferred:
            cache_advice.add_paths(*_collect_ready_prefetch_paths())
            cache_advice.reset()
            retry_res = await wait_for_stage3_ram_gate(
                "gallery_retry",
                max_wait_s=STAGE3_GALLERY_RETRY_MAX_WAIT_S,
                cache_advice=cache_advice,
                allow_degraded=True,
            )
            if retry_res:
                degraded = retry_res == "degraded"
                LOGS.info(
                    "[Stage3Gate] RAM recovered; running previously deferred gallery%s",
                    " (low-RAM degraded mode)" if degraded else "",
                )
                await _run_gallery(low_memory=degraded)
            else:
                LOGS.warning(
                    "[%s] Stage 3 screenshots skipped: reason=ram_gate_deferred", tag
                )
                gallery_outcome = "skipped:ram_gate_deferred"
    finally:
        if shared_pool_dir:
            await file_io(s_remove_fn, shared_pool_dir, folders=True)

    if gallery_outcome:
        await _record_gallery_timeline_outcome(timeline_job_id, gallery_outcome)
    return out_profile
