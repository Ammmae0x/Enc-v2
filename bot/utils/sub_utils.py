"""Subtitle burn-in engine (`P12`: `/hardsub` & `-hardsub [idx|lang]`).

Supports text subtitles (`ass`/`ssa`/`subrip`/`webvtt`/`mov_text`) with automatic
MKV font-attachment extraction (`-dump_attachment:t ""`) as well as bitmap subtitles
(`hdmv_pgs_subtitle`/`dvd_subtitle`) via `overlay` filtergraph, stripping redundant
soft subtitle maps (`-map 0:s`).
"""

from __future__ import annotations

from bot.utils.file_io import file_io
import asyncio
import codecs
import os
import re
import shlex
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot import LOGS, _bot, conf
from bot.utils.bot_utils import hbs
from bot.utils.os_utils import sanitize_filename
from bot.utils.sample_utils import (
    get_media_tool_semaphore,
    is_http_url,
    probe_media_details,
    run_subprocess_exec,
)
from bot.utils.ui_utils import html_escape

TEXT_SUB_CODECS = frozenset({"ass", "ssa", "subrip", "srt", "webvtt", "mov_text", "text"})
BITMAP_SUB_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"})
EXTERNAL_SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub"})

_LANG_CANONICAL: dict[str, str] = {
    "ar": "ara", "ara": "ara", "arabic": "ara", "arb": "ara",
    "en": "eng", "eng": "eng", "english": "eng",
    "ja": "jpn", "jp": "jpn", "jpn": "jpn", "japanese": "jpn",
    "es": "spa", "spa": "spa", "spanish": "spa",
    "fr": "fra", "fre": "fra", "fra": "fra", "french": "fra",
    "de": "deu", "ger": "deu", "deu": "deu", "german": "deu",
    "it": "ita", "ita": "ita", "italian": "ita",
    "pt": "por", "por": "por", "portuguese": "por",
    "ru": "rus", "rus": "rus", "russian": "rus",
    "zh": "zho", "chi": "zho", "zho": "zho", "chinese": "zho",
    "ko": "kor", "kor": "kor", "korean": "kor",
    "tr": "tur", "tur": "tur", "turkish": "tur",
    "id": "ind", "ind": "ind", "indonesian": "ind",
    "hi": "hin", "hin": "hin", "hindi": "hin",
    "ur": "urd", "urd": "urd", "urdu": "urd",
}


def _canon_lang(code: str | None) -> str:
    low = str(code or "").strip().lower()
    if not low:
        return ""
    if low in _LANG_CANONICAL:
        return _LANG_CANONICAL[low]
    base = low.split("-", 1)[0].split("_", 1)[0]
    if base in _LANG_CANONICAL:
        return _LANG_CANONICAL[base]
    from bot.utils.track_utils import normalize_lang_code

    canonical = normalize_lang_code(base, preserve_unknown=True)
    return _LANG_CANONICAL.get(canonical, canonical)


def _bomless_utf16_codec(prefix: bytes, size: int) -> str | None:
    if size % 2:
        return None
    even_nuls = prefix[::2].count(0)
    odd_nuls = prefix[1::2].count(0)
    threshold = max(4, len(prefix) // 8)
    if max(even_nuls, odd_nuls) >= threshold and max(even_nuls, odd_nuls) > 4 * min(even_nuls, odd_nuls):
        return "utf-16-be" if even_nuls > odd_nuls else "utf-16-le"
    return None


def _is_large_plain_utf8(reader) -> bool:
    """Validate large regular UTF-8 files without allocating an entire decoded string."""
    info = os.fstat(reader.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_size < 1024 * 1024:
        return False
    try:
        prefix = reader.read(2048)
        if prefix.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xef\xbb\xbf")):
            return False
        if _bomless_utf16_codec(prefix, info.st_size):
            return False
        reader.seek(0)
        decoder = codecs.getincrementaldecoder("utf-8")()
        total = 0
        while chunk := reader.read(64 * 1024):
            decoder.decode(chunk)
            total += len(chunk)
        decoder.decode(b"", final=True)
        return total == info.st_size
    except UnicodeDecodeError:
        return False
    finally:
        reader.seek(0)


def _stage_large_identified_subtitle(reader, dst_path: str) -> bool:
    """Normalize known large text encodings with a bounded, disk-backed staging file."""
    info = os.fstat(reader.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_size < 1024 * 1024:
        return False

    try:
        prefix = reader.read(2048)
        bomless = False
        if prefix.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            codec = "utf-32"
        elif prefix.startswith((b"\xff\xfe", b"\xfe\xff")):
            codec = "utf-16"
        elif prefix.startswith(b"\xef\xbb\xbf"):
            codec = "utf-8-sig"
        else:
            codec = _bomless_utf16_codec(prefix, info.st_size)
            bomless = True
        if not codec:
            return False
        reader.seek(0)
        decoder = codecs.getincrementaldecoder(codec)()
        try:
            staged = tempfile.TemporaryFile(dir=os.path.dirname(os.path.abspath(dst_path)))
        except OSError:
            # An existing writable destination may not allow a new sibling.
            return False
        with staged:
            total = 0
            has_newline = False
            try:
                while chunk := reader.read(64 * 1024):
                    total += len(chunk)
                    decoded = decoder.decode(chunk)
                    if bomless:
                        if "\x00" in decoded:
                            return False
                        has_newline |= "\n" in decoded
                    staged.write(decoded.encode("utf-8"))
                decoded = decoder.decode(b"", final=True)
                if bomless:
                    if "\x00" in decoded:
                        return False
                    has_newline |= "\n" in decoded
                staged.write(decoded.encode("utf-8"))
                if total != info.st_size or (bomless and not has_newline):
                    return False
                staged.seek(0)
            except (UnicodeDecodeError, OSError):
                # Do not publish any partial output; keep the existing fallback.
                return False
            # The complete conversion is now validated. This stays bounded even
            # if source and destination name the same file (or hard link).
            with open(dst_path, "wb") as writer:
                shutil.copyfileobj(staged, writer, length=64 * 1024)
            return True
    finally:
        reader.seek(0)


def _stage_utf8_subtitle_file(src_path: str, dst_path: str) -> None:
    """Copy `src_path` to `dst_path`, normalizing non-UTF-8 encodings (UTF-16, CP1256, etc.) to UTF-8."""
    with Path(src_path).open("rb") as reader:
        plain_utf8 = _is_large_plain_utf8(reader)
        if not plain_utf8 and _stage_large_identified_subtitle(reader, dst_path):
            return
        raw = b"" if plain_utf8 else reader.read()
    if plain_utf8:
        if os.path.abspath(src_path) != os.path.abspath(dst_path):
            shutil.copy2(src_path, dst_path)
        return
    with open(dst_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(decode_subtitle_text(raw))


def decode_subtitle_text(raw: bytes) -> str:
    """Decode bounded subtitle text, preferring explicit markers and valid UTF-8."""
    decoded: str | None = None

    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        try:
            decoded = raw.decode("utf-32")
        except UnicodeDecodeError:
            decoded = None
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            decoded = raw.decode("utf-16")
        except UnicodeDecodeError:
            decoded = None
    elif raw.startswith(b"\xef\xbb\xbf"):
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = None
    else:
        # BOM-less ASCII-heavy UTF-16 also decodes as UTF-8, but with NUL
        # padding. Recognize consistent byte alignment before that fast path.
        codec = _bomless_utf16_codec(raw[:2048], len(raw))
        if codec:
            try:
                candidate = raw.decode(codec)
                if "\n" in candidate and "\x00" not in candidate:
                    decoded = candidate
            except UnicodeDecodeError:
                pass
        if decoded is None:
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                pass

    if decoded is None:
        try:
            from charset_normalizer import from_bytes

            _iso = [
                "utf_8", "utf_16", "utf_16_le", "utf_16_be",
                "cp1256", "cp1252", "cp1251", "iso8859_6",
                "shift_jis", "gbk", "euc_kr",
            ]
            best = from_bytes(raw, cp_isolation=_iso).best()
            if best is not None:
                cand_txt = str(best)
                if best.encoding == "cp1251" and any(
                    any(c.islower() for c in w) and any(c.isupper() for c in w[1:])
                    for w in cand_txt.split()
                    if len(w) >= 2
                ):
                    try:
                        cand_txt = raw.decode("cp1256")
                    except UnicodeDecodeError:
                        pass
                decoded = cand_txt
        except Exception:
            decoded = None

    if decoded is None:
        for enc in ("cp1256", "cp1252", "iso-8859-6", "latin-1"):
            try:
                decoded = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue

    if decoded is None:
        decoded = raw.decode("utf-8", errors="replace")

    return decoded


def is_external_subtitle_file(filename: str | None) -> bool:
    ext = Path(str(filename or "")).suffix.lower()
    return ext in EXTERNAL_SUB_EXTS


def escape_ffmpeg_sub_path(path: str) -> str:
    """Escape a file or directory path using FFmpeg's 2-level filtergraph escaping.

    Level 1 (`av_opt` inside `subtitles`): escapes `\\`, `:`, `=`, `'`.
    Level 2 (`avfilter_graph_parse2`): escapes `\\`, `'`, `,`, `;`, `[`, `]`.
    Handles Linux paths with colons/quotes/brackets (e.g. `Re:Zero`, `JoJo's`) as
    well as Windows drive-letter paths (`C:/...`).
    """
    p = str(path or "").replace("\\", "/")
    # Level 1: subtitles filter option value
    p = p.replace("\\", "\\\\").replace(":", "\\:").replace("=", "\\=").replace("'", "\\'")
    # Level 2: filtergraph parser
    p = (
        p.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    return p


def classify_subtitle_codec(codec_name: str | None) -> str:
    """Return `'text'`, `'bitmap'`, or `'unknown'` for an ffprobe subtitle `codec_name`."""
    low = str(codec_name or "").strip().lower()
    if low in BITMAP_SUB_CODECS or "pgs" in low or "dvd_sub" in low or "dvb_sub" in low:
        return "bitmap"
    if low in TEXT_SUB_CODECS or any(k in low for k in ("ass", "ssa", "srt", "subrip", "webvtt", "vtt", "text")):
        return "text"
    return "unknown"


def _normalize_sub_entry(st: dict[str, Any], rel_idx: int) -> dict[str, Any]:
    codec = str(st.get("codec_name") or "").strip().lower()
    tags = st.get("tags") if isinstance(st.get("tags"), dict) else {}
    disp = st.get("disposition") if isinstance(st.get("disposition"), dict) else {}
    kind = classify_subtitle_codec(codec)
    return {
        "stream_index": int(st.get("index", rel_idx)),
        "sub_rel_index": int(rel_idx),
        "codec_name": codec or "unknown",
        "language": str(tags.get("language") or "und").strip().lower(),
        "title": str(tags.get("title") or "").strip(),
        "default": bool(disp.get("default")),
        "forced": bool(disp.get("forced")),
        "is_bitmap": kind == "bitmap",
        "is_text": kind == "text",
        "kind": kind,
    }


def select_subtitle_stream(
    subtitle_streams: list[dict[str, Any]],
    selector: str | None = None,
) -> dict[str, Any] | None:
    """Select an embedded subtitle track by 0-based index, absolute stream index, language, or title."""
    if not subtitle_streams:
        return None

    entries = [_normalize_sub_entry(st, idx) for idx, st in enumerate(subtitle_streams)]
    sel = str(selector or "").strip()
    low = sel.lower()

    if not low or low in ("auto", "default", "true", "on", "yes"):
        for ent in entries:
            if ent["default"] and ent["is_text"]:
                return ent
        for ent in entries:
            if ent["default"]:
                return ent
        for ent in entries:
            if ent["is_text"]:
                return ent
        return entries[0]

    # Numeric selector: prefer 0-based subtitle-relative index, fallback to absolute stream index
    if sel.isdigit():
        num = int(sel)
        if 0 <= num < len(entries):
            return entries[num]
        for ent in entries:
            if ent["stream_index"] == num:
                return ent
        return None

    # Language code match (handles ar/ara/arabic, en/eng/english, etc.)
    want_lang = _canon_lang(low)
    lang_matches = [
        ent for ent in entries
        if ent["language"] == low or (want_lang and _canon_lang(ent["language"]) == want_lang)
    ]
    if lang_matches:
        # A language request should prefer full subtitles over forced signs.
        # Automatic/default and explicit title/index selection remain unchanged.
        lang_matches.sort(
            key=lambda e: (
                0 if not e["forced"] else 1,
                0 if e["default"] else 1,
                0 if e["is_text"] else 1,
                e["sub_rel_index"],
            )
        )
        return lang_matches[0]

    # Fallback: title substring match (e.g. "signs", "arabic", "full")
    for ent in entries:
        if low in ent["title"].lower():
            return ent

    return None


def format_sub_tracks_list(subtitle_streams: list[dict[str, Any]]) -> str:
    """Render a compact list of embedded subtitle tracks for error/help messages."""
    if not subtitle_streams:
        return "(no embedded subtitle tracks found)"
    lines = []
    for idx, st in enumerate(subtitle_streams[:15]):
        ent = _normalize_sub_entry(st, idx)
        kind_tag = "bitmap" if ent["is_bitmap"] else ent["codec_name"]
        title_bit = f' — "{ent["title"][:36]}"' if ent["title"] else ""
        def_bit = " [default]" if ent["default"] else ""
        lines.append(f"{idx}: {ent['language']} ({kind_tag}){title_bit}{def_bit}")
    return "\n".join(lines)


async def _run_subprocess_in_cwd(
    argv: list[str],
    *,
    cwd: str,
    timeout: float = 60.0,
) -> tuple[int, str, str]:
    """Run argv without a shell inside a specific working directory (for `-dump_attachment:t`)."""
    # Limit retention while reading both pipes, not after the entire
    # subprocess output has already accumulated in memory.
    return await run_subprocess_exec(
        argv, cwd=cwd, timeout=timeout, max_stdout=65_536, max_stderr=65_536,
    )


async def dump_mkv_font_attachments(
    src_path: str,
    fonts_dir: str,
    *,
    timeout: float = 45.0,
) -> list[str]:
    """Dump embedded MKV font attachments (`ffmpeg -dump_attachment:t ""`) into `fonts_dir`."""
    await file_io(os.makedirs, fonts_dir, exist_ok=True)
    if not src_path or is_http_url(src_path) or not await file_io(os.path.isfile, src_path):
        return []

    abs_src = os.path.abspath(src_path)
    argv = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-dump_attachment:t",
        "",
        "-i",
        abs_src,
    ]
    try:
        # FFmpeg intentionally exits non-zero when -dump_attachment has no output file;
        # attachments are already written to fonts_dir.
        await _run_subprocess_in_cwd(argv, cwd=fonts_dir, timeout=timeout)
    except Exception as exc:
        LOGS.debug(f"[hardsub] Font attachment dump warning: {exc}")

    try:
        def list_fonts():
            return sorted(
                os.path.join(fonts_dir, name)
                for name in os.listdir(fonts_dir)
                if os.path.isfile(os.path.join(fonts_dir, name))
            )

        return await file_io(list_fonts)
    except OSError:
        return []


async def extract_subtitle_and_fonts(
    src_path: str,
    sub_info: dict[str, Any],
    work_dir: str,
    *,
    timeout: float = 120.0,
) -> tuple[str | None, str]:
    """Extract selected subtitle track + MKV font attachments into `work_dir`.

    Returns `(extracted_sub_path_or_None_for_bitmap, fonts_dir)`.
    Caller MUST clean up `work_dir` in a `finally:` block.
    """
    await file_io(os.makedirs, work_dir, exist_ok=True)
    fonts_dir = os.path.join(work_dir, "fonts")
    await file_io(os.makedirs, fonts_dir, exist_ok=True)

    await dump_mkv_font_attachments(src_path, fonts_dir, timeout=min(45.0, timeout))

    if sub_info.get("is_bitmap"):
        return None, fonts_dir

    codec = str(sub_info.get("codec_name") or "").lower()
    rel_idx = int(sub_info.get("sub_rel_index", 0))
    if codec in ("ass", "ssa"):
        ext = ".ass"
        sub_codec = "copy"
    elif codec == "webvtt":
        ext = ".vtt"
        sub_codec = "copy"
    elif codec == "mov_text":
        ext = ".srt"
        sub_codec = "srt"
    else:
        ext = ".srt"
        sub_codec = "copy" if codec in ("subrip", "srt") else "srt"

    sub_out = os.path.join(work_dir, f"hardsub_s{rel_idx}{ext}")
    argv = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_path),
        "-map",
        f"0:s:{rel_idx}",
        "-c:s",
        sub_codec,
        sub_out,
    ]
    rc, _, err_txt = await run_subprocess_exec(argv, timeout=timeout)
    if (rc != 0 or not await file_io(os.path.isfile, sub_out) or await file_io(os.path.getsize, sub_out) <= 0) and sub_codec == "copy":
        # Fallback conversion to SRT if stream-copy mux failed
        sub_out = os.path.join(work_dir, f"hardsub_s{rel_idx}.srt")
        fb_argv = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src_path),
            "-map",
            f"0:s:{rel_idx}",
            "-c:s",
            "srt",
            sub_out,
        ]
        rc, _, err_txt = await run_subprocess_exec(fb_argv, timeout=timeout)

    if rc != 0 or not await file_io(os.path.isfile, sub_out) or await file_io(os.path.getsize, sub_out) <= 0:
        raise RuntimeError(
            f"Failed to extract subtitle track s:{rel_idx} ({codec}): {(err_txt or '').strip()[-240:]}"
        )
    try:
        await file_io(_stage_utf8_subtitle_file, sub_out, sub_out)
    except Exception:
        pass
    return sub_out, fonts_dir


def _parse_abs_stream_idx(spec: str) -> int | None:
    m = re.fullmatch(r"0:(\d+)\??", str(spec or "").strip().lower())
    return int(m.group(1)) if m else None


def strip_subtitle_maps_and_codecs(
    tokens: list[str],
    *,
    subtitle_stream_indices: Any | None = None,
) -> list[str]:
    """Remove redundant `-map 0:s*` / `-map 0:<sub_idx>` and `-c:s`/`-codec:s`/`-scodec` tokens."""
    from bot.workers.encoders.encode import _find_ffmpeg_output_pos

    sub_idx_set: set[int] = set()
    for val in (subtitle_stream_indices or ()):
        try:
            sub_idx_set.add(int(val))
        except (TypeError, ValueError):
            pass

    cleaned: list[str] = []
    has_sn = False
    has_map_all = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if low == "-sn":
            has_sn = True
            cleaned.append(tok)
            i += 1
            continue

        if low == "-map" and nxt is not None:
            spec = nxt.strip().lower()
            abs_idx = _parse_abs_stream_idx(spec)
            # Drop positive subtitle stream maps like 0:s, 0:s?, 0:s:0, or probed 0:<sub_idx>
            if spec.startswith("0:s") or spec.startswith("0:s:") or (abs_idx is not None and abs_idx in sub_idx_set):
                i += 2
                continue
            if spec in ("0", "0?"):
                has_map_all = True
            cleaned.extend([tok, nxt])
            i += 2
            continue

        if low.startswith("-map="):
            spec = low.split("=", 1)[1].strip()
            abs_idx = _parse_abs_stream_idx(spec)
            if spec.startswith("0:s") or (abs_idx is not None and abs_idx in sub_idx_set):
                i += 1
                continue
            if spec in ("0", "0?"):
                has_map_all = True

        if low in ("-c:s", "-codec:s", "-scodec") or low.startswith(("-c:s:", "-codec:s:")):
            i += 2 if nxt is not None else 1
            continue

        if any(low.startswith(p) for p in ("-c:s=", "-codec:s=", "-scodec=")):
            i += 1
            continue

        if low in ("-disposition:s",) or low.startswith("-disposition:s:"):
            i += 2 if nxt is not None else 1
            continue

        cleaned.append(tok)
        i += 1

    if not has_sn and (has_map_all or not any(t.lower() == "-map" or t.lower().startswith("-map=") for t in cleaned)):
        out_pos = _find_ffmpeg_output_pos(cleaned)
        cleaned = cleaned[:out_pos] + ["-sn"] + cleaned[out_pos:]
    return cleaned


SUB_BURN_STYLES = {
    "clean": "FontSize=22,Outline=2,Shadow=0,MarginV=20",
    "cinema": "FontSize=24,Outline=2,Shadow=1,MarginV=34",
    "high_contrast": "FontSize=26,Outline=3,Shadow=2,MarginV=24",
}


def build_text_sub_filter(
    sub_path: str, fonts_dir: str | None = None, *, style="original", delay_ms=0,
) -> str:
    """Apply text styling and offset the subtitle clock while preserving video PTS."""
    expression = f"subtitles=filename={escape_ffmpeg_sub_path(sub_path)}"
    if fonts_dir:
        expression += f":fontsdir={escape_ffmpeg_sub_path(fonts_dir)}"
    if style in SUB_BURN_STYLES:
        expression += f":force_style='{SUB_BURN_STYLES[style]}'"
    if delay_ms:
        from bot.utils.intel_settings import validate

        offset = validate("sub_delay_ms", delay_ms) / 1000
        # Round both conversions to the same frame timebase so they cancel.
        expression = (
            f"setpts=PTS-round({offset:.3f}/TB),{expression},"
            f"setpts=PTS+round({offset:.3f}/TB)"
        )
    return expression


def _inject_bitmap_sub_overlay(
    tokens: list[str],
    sub_rel_idx: int,
    *,
    video_stream_indices: Any | None = None,
) -> list[str] | None:
    """Inject PGS/DVD bitmap subtitle `overlay` into `-filter_complex` and rewire video map."""
    from bot.workers.encoders.encode import _find_ffmpeg_output_pos

    vid_idx_set: set[int] = set()
    for val in (video_stream_indices or ()):
        if isinstance(val, bool):
            continue
        try:
            vid_idx_set.add(int(val))
        except (TypeError, ValueError):
            pass

    out_cmd = list(tokens)
    vf_idx: int | None = None
    fc_idx: int | None = None
    for idx, tok in enumerate(out_cmd):
        low = tok.lower()
        if low in ("-vf", "-filter:v") and idx + 1 < len(out_cmd):
            vf_idx = idx
        elif low in ("-filter_complex", "-lavfi") and idx + 1 < len(out_cmd):
            fc_idx = idx

    sub_pad = f"[0:s:{int(sub_rel_idx)}]"
    scale_overlay_suffix = (
        "scale2ref=w=main_w:h=main_h:force_original_aspect_ratio=decrease[hsub][vref];"
        "[vref][hsub]overlay=(W-w)/2:(H-h)/2:eof_action=pass:format=auto"
    )
    if fc_idx is not None:
        raw_fc = out_cmd[fc_idx + 1].strip()
        if "[vout]" in raw_fc:
            out_cmd[fc_idx + 1] = f"{raw_fc};{sub_pad}[vout]{scale_overlay_suffix}[vsub]"
            for idx, tok in enumerate(out_cmd):
                if tok.lower() == "-map" and idx + 1 < len(out_cmd) and out_cmd[idx + 1] == "[vout]":
                    out_cmd[idx + 1] = "[vsub]"
            return out_cmd

        # Existing custom filter_complex without [vout]: match [0:v], [0:v:0], or probed [0:<vid_idx>]
        n = 1
        while f"[vsub{n}]" in raw_fc:
            n += 1
        vsub = f"[vsub{n}]"
        if vid_idx_set:
            idx_alts = "".join(f"|{v}" for v in sorted(vid_idx_set))
            pad_re = re.compile(rf"\[0:(?:v(?::0)?{idx_alts})\]", re.IGNORECASE)
        else:
            pad_re = re.compile(r"\[0:(?:v(?::0)?|0)\]", re.IGNORECASE)
        m = pad_re.search(raw_fc)
        if m:
            matched_pad = m.group(0)
            updated = raw_fc[:m.start()] + vsub + raw_fc[m.end():]
            out_cmd[fc_idx + 1] = f"{sub_pad}{matched_pad}{scale_overlay_suffix}{vsub};{updated}"
            return out_cmd

        if not raw_fc.startswith("["):
            out_cmd[fc_idx + 1] = f"{sub_pad}[0:v]{scale_overlay_suffix}{vsub};{vsub}{raw_fc}"
            return out_cmd

        # No matched input or output video pad in labeled -filter_complex -> abort rather than creating unconnected [vsub]
        return None

    existing_vf = ""
    if vf_idx is not None:
        existing_vf = str(out_cmd[vf_idx + 1]).strip()
        del out_cmd[vf_idx : vf_idx + 2]

    v_pad = f"[0:{min(vid_idx_set)}]" if vid_idx_set else "[0:V:0]"
    if existing_vf:
        fc = f"{v_pad}{existing_vf}[vbase];{sub_pad}[vbase]{scale_overlay_suffix}[vsub]"
    else:
        fc = f"{sub_pad}{v_pad}{scale_overlay_suffix}[vsub]"

    rewired = False
    has_map_all = False
    has_any_map = False
    for idx, tok in enumerate(out_cmd):
        if tok.lower() == "-map" and idx + 1 < len(out_cmd):
            has_any_map = True
            spec = str(out_cmd[idx + 1]).strip()
            low_spec = spec.lower().rstrip("?")
            if low_spec.startswith("-"):
                continue
            abs_idx = _parse_abs_stream_idx(spec)
            is_video_abs = abs_idx is not None and (
                (abs_idx in vid_idx_set) if vid_idx_set else (abs_idx == 0)
            )
            if low_spec == "0:v" or low_spec.startswith("0:v:") or is_video_abs:
                out_cmd[idx + 1] = "[vsub]"
                rewired = True
            elif low_spec == "0":
                has_map_all = True

    out_pos = _find_ffmpeg_output_pos(out_cmd)
    inject_args = ["-filter_complex", fc]
    if not rewired:
        if has_map_all:
            inject_args.extend(["-map", "-0:v", "-map", "[vsub]"])
        elif not has_any_map:
            inject_args.extend(["-map", "[vsub]", "-map", "0:a?"])
        else:
            inject_args.extend(["-map", "[vsub]"])
    out_cmd[out_pos:out_pos] = inject_args
    return out_cmd


def inject_hardsub_into_ffmpeg_cmd(
    cmd: Any,
    *,
    sub_path: str | None = None,
    fonts_dir: str | None = None,
    bitmap_sub_rel_idx: int | None = None,
    style: str = "original",
    delay_ms: int = 0,
    video_stream_indices: Any | None = None,
    subtitle_stream_indices: Any | None = None,
) -> tuple[Any, str | None]:
    """Inject text `subtitles=...:fontsdir=...` or bitmap `overlay` burn-in and strip `-map 0:s`."""
    if not cmd or (not sub_path and bitmap_sub_rel_idx is None):
        return cmd, None

    from bot.utils.video_filters import _detect_cmd_video_target
    from bot.workers.encoders.encode import (
        _cmd_tokens,
        _find_ffmpeg_token_index,
        _has_unquoted_shell_ops,
    )

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, None

    tokens = _cmd_tokens(cmd)
    if not tokens or _find_ffmpeg_token_index(tokens) is None:
        return cmd, None

    # Cannot burn subtitles into a stream-copied video track
    if _detect_cmd_video_target(tokens)[0] == "copy":
        return cmd, None

    if bitmap_sub_rel_idx is not None:
        rewritten = _inject_bitmap_sub_overlay(
            tokens,
            int(bitmap_sub_rel_idx),
            video_stream_indices=video_stream_indices,
        )
        if rewritten is None:
            return cmd, None
        rewritten = strip_subtitle_maps_and_codecs(
            rewritten,
            subtitle_stream_indices=subtitle_stream_indices,
        )
        note = f"Hardsub bitmap overlay (s:{int(bitmap_sub_rel_idx)})"
    else:
        from bot.utils.video_filters import inject_vf_filter

        flt = build_text_sub_filter(str(sub_path), fonts_dir=fonts_dir, style=style, delay_ms=delay_ms)
        rewritten = inject_vf_filter(
            tokens, flt, before_scale=False, video_stream_indices=video_stream_indices
        )
        rewritten = strip_subtitle_maps_and_codecs(
            list(rewritten),
            subtitle_stream_indices=subtitle_stream_indices,
        )
        note = f"Hardsub ({os.path.basename(str(sub_path))})"

    if is_list:
        return rewritten, note
    return " ".join(shlex.quote(t) for t in rewritten), note


@dataclass
class HardsubOptions:
    selector: str | None = None
    crf: int = 23
    preset: str = "veryfast"
    codec: str = "libx264"


def parse_hardsub_args(args: str | None) -> tuple[HardsubOptions, list[str]]:
    """Parse `/hardsub [idx|lang] [-q <crf>] [-pre <preset>] [-c libx264|libx265] [url]`."""
    opts = HardsubOptions()
    positionals: list[str] = []
    raw = str(args or "").strip()
    if not raw:
        return opts, positionals

    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if low in ("-q", "-crf", "--crf"):
            if nxt is None or not nxt.isdigit() or not (0 <= int(nxt) <= 51):
                raise ValueError("CRF (-q) must be an integer between 0 and 51.")
            opts.crf = int(nxt)
            i += 2
            continue
        if low in ("-pre", "-preset", "--preset"):
            if nxt is None or not nxt.strip():
                raise ValueError(f"Missing preset after {tok}.")
            opts.preset = nxt.strip()
            i += 2
            continue
        if low in ("-c", "-c:v", "--codec"):
            if nxt is None or nxt.strip().lower() not in ("libx264", "libx265", "h264", "hevc"):
                raise ValueError("Codec (-c) must be libx264 or libx265.")
            c_low = nxt.strip().lower()
            opts.codec = "libx265" if c_low in ("libx265", "hevc") else "libx264"
            i += 2
            continue
        if low in ("-s", "-sub", "--sub", "-t", "--track"):
            if nxt is None or not nxt.strip():
                raise ValueError(f"Missing subtitle selector after {tok}.")
            opts.selector = nxt.strip()
            i += 2
            continue
        if tok.startswith("-"):
            raise ValueError(f"Unknown flag {tok!r}. Use [idx|lang], -q <crf>, -pre <preset>, or -c libx264|libx265.")
        if opts.selector is None and not is_http_url(tok) and not os.path.isfile(tok):
            opts.selector = tok.strip()
        else:
            positionals.append(tok)
        i += 1

    return opts, positionals


_MP4_SAFE_AUDIO_CODECS = frozenset({"aac", "mp3", "ac3", "eac3", "alac", "mp2"})


def choose_hardsub_output_ext(
    src_name: str,
    video_codec: str,
    audio_streams: list[dict[str, Any]] | None = None,
) -> str:
    """Choose safe container extension for `-c:a copy` hardsub output (never muxes Opus/FLAC/DTS into MP4)."""
    if str(video_codec or "").strip().lower() != "libx264":
        return ".mkv"
    src_ext = Path(str(src_name or "")).suffix.lower()
    if src_ext not in (".mp4", ".m4v", ".mov"):
        return ".mkv"
    for st in (audio_streams or []):
        ac = str(st.get("codec_name") or "").strip().lower()
        if ac and ac not in _MP4_SAFE_AUDIO_CODECS:
            return ".mkv"
    return ".mp4"


async def run_standalone_hardsub(
    video_path: str,
    work_dir: str,
    opts: HardsubOptions | None = None,
    *,
    external_sub_path: str | None = None,
    output_name: str | None = None,
    on_status: Callable[[str], Any] | None = None,
    timeout: float = 3600.0,
) -> tuple[str, dict[str, Any]]:
    """Burn embedded or external subtitles into `video_path` inside `work_dir` with full temp cleanup."""
    from bot.workers.encoders.encode import apply_cgroup_tune, apply_ffmpeg_nice_args

    eff_opts = opts or HardsubOptions()
    await file_io(os.makedirs, work_dir, exist_ok=True)
    sub_tmp = os.path.join(work_dir, f"sub_extract_{uuid.uuid4().hex[:8]}")

    base_name = sanitize_filename(output_name or os.path.basename(video_path) or "video.mkv")
    stem = Path(base_name).stem

    try:
        await file_io(os.makedirs, sub_tmp, exist_ok=True)
        fonts_dir = os.path.join(sub_tmp, "fonts")
        sub_path: str | None = None
        bitmap_idx: int | None = None
        sub_meta: dict[str, Any] = {}

        meta: dict[str, Any] = {}
        try:
            meta = await probe_media_details(video_path)
        except Exception:
            if not external_sub_path:
                raise
        out_ext = choose_hardsub_output_ext(
            base_name,
            eff_opts.codec,
            meta.get("audio_streams") if isinstance(meta, dict) else None,
        )
        out_path = os.path.join(work_dir, f"{stem}_[hardsub]{out_ext}")

        if external_sub_path:
            if not await file_io(os.path.isfile, external_sub_path):
                raise FileNotFoundError(f"External subtitle file not found: {external_sub_path}")
            # Copy into sub_tmp as UTF-8 with a clean ASCII filename to avoid encoding/path edge cases
            ext_sub_ext = Path(external_sub_path).suffix.lower() or ".srt"
            sub_path = os.path.join(sub_tmp, f"external_sub{ext_sub_ext}")
            await file_io(_stage_utf8_subtitle_file, external_sub_path, sub_path)
            await dump_mkv_font_attachments(video_path, fonts_dir)
            sub_meta = {
                "source": "external",
                "codec_name": ext_sub_ext.lstrip("."),
                "language": "ext",
                "title": os.path.basename(external_sub_path),
                "is_bitmap": False,
            }
        else:
            sub_streams = meta.get("subtitle_streams") or []
            if not sub_streams:
                raise ValueError("No embedded subtitle tracks found in this video.")
            chosen = select_subtitle_stream(sub_streams, eff_opts.selector)
            if chosen is None:
                avail = format_sub_tracks_list(sub_streams)
                raise ValueError(
                    f"Subtitle track {eff_opts.selector!r} not found.\nAvailable tracks:\n{avail}"
                )
            if on_status:
                res = on_status(
                    f"Extracting subtitle track #{chosen['sub_rel_index']} ({chosen['language']} {chosen['codec_name']}) & fonts…"
                )
                if hasattr(res, "__await__"):
                    await res
            sub_path, fonts_dir = await extract_subtitle_and_fonts(video_path, chosen, sub_tmp)
            if chosen["is_bitmap"]:
                bitmap_idx = int(chosen["sub_rel_index"])
            sub_meta = dict(chosen)
            sub_meta["source"] = "embedded"

        _vid_streams = (meta.get("video_streams") if isinstance(meta, dict) else None) or []
        _sub_streams = (meta.get("subtitle_streams") if isinstance(meta, dict) else None) or []
        _vid_indices = [int(s["index"]) for s in _vid_streams if isinstance(s, dict) and s.get("index") is not None]
        _sub_indices = [int(s["index"]) for s in _sub_streams if isinstance(s, dict) and s.get("index") is not None]
        _primary_v_map = f"0:{_vid_indices[0]}" if _vid_indices else "0:v:0"

        base_argv: list[str] = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_path),
            "-map",
            _primary_v_map,
            "-map",
            "0:a?",
            "-c:v",
            eff_opts.codec,
            "-preset",
            eff_opts.preset,
            "-crf",
            str(eff_opts.crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
        ]
        if out_ext == ".mp4":
            base_argv.extend(["-movflags", "+faststart"])
        base_argv.append(out_path)

        from bot.utils.video_filters import maybe_apply_hdr_tonemap

        base_argv, _ = maybe_apply_hdr_tonemap(base_argv, meta if isinstance(meta, dict) else None, hdr_mode="auto")

        from bot.utils.intel_settings import get_runtime_flag

        final_argv, applied_note = inject_hardsub_into_ffmpeg_cmd(
            base_argv,
            sub_path=sub_path,
            fonts_dir=fonts_dir,
            bitmap_sub_rel_idx=bitmap_idx,
            style=get_runtime_flag("sub_burn_style"),
            delay_ms=get_runtime_flag("sub_delay_ms"),
            video_stream_indices=_vid_indices or None,
            subtitle_stream_indices=_sub_indices or None,
        )
        if getattr(_bot, "auto_cgroup_tune", getattr(conf, "AUTO_CGROUP_TUNE", True)):
            final_argv, _ = await asyncio.to_thread(
                apply_cgroup_tune, final_argv,
                src_width=int(meta.get("width") or 0), src_height=int(meta.get("height") or 0),
                src_codec=meta.get("vcodec"), src_fps=meta.get("fps"),
                pix_fmt=meta.get("pix_fmt") or "", bit_depth=int(meta.get("bit_depth") or 0),
            )
        final_argv = apply_ffmpeg_nice_args(list(final_argv))

        if on_status:
            res = on_status(f"Burning subtitles ({eff_opts.codec} CRF {eff_opts.crf})…")
            if hasattr(res, "__await__"):
                await res

        async with get_media_tool_semaphore():
            rc, _, err_txt = await run_subprocess_exec(final_argv, timeout=timeout)
            if rc != 0 or not await file_io(os.path.isfile, out_path) or await file_io(os.path.getsize, out_path) <= 0:
                raise RuntimeError(
                    f"FFmpeg hardsub failed (rc={rc}): {(err_txt or '').strip()[-300:]}"
                )

        sub_meta["note"] = applied_note or ""
        return out_path, sub_meta
    finally:
        await file_io(shutil.rmtree, sub_tmp, ignore_errors=True)


def format_hardsub_caption_html(
    filename: str,
    sub_meta: dict[str, Any],
    opts: HardsubOptions,
    *,
    out_size: int = 0,
) -> str:
    """Format concise Telegram HTML caption for standalone `/hardsub` output."""
    safe_name = html_escape(str(filename or "video")[:180])
    lang = str(sub_meta.get("language") or "und").upper()
    codec = str(sub_meta.get("codec_name") or "sub").upper()
    mode = "Bitmap Overlay" if sub_meta.get("is_bitmap") else f"Text ({codec})"
    title_bit = f" — {html_escape(str(sub_meta['title'])[:40])}" if sub_meta.get("title") else ""
    sz_bit = f" | <b>Size:</b> <code>{html_escape(hbs(out_size))}</code>" if out_size > 0 else ""
    return (
        f"<b>📝 Hardsubbed Video</b>\n"
        f"<code>{safe_name}</code>\n"
        f"• <b>Subtitle:</b> <code>{html_escape(lang)}</code> · <code>{html_escape(mode)}</code>{title_bit}\n"
        f"• <b>Encode:</b> <code>{html_escape(opts.codec)}</code> CRF <code>{opts.crf}</code> "
        f"(<code>{html_escape(opts.preset)}</code>){sz_bit}"
    )


_PENDING_EXTERNAL_SUBS: OrderedDict[tuple[Any, Any], dict[str, Any]] = OrderedDict()
_PENDING_SUB_CAP = 16
_PENDING_SUB_TTL = 900.0
_PENDING_SUB_LOCK = threading.Lock()


def reset_pending_hardsub_files() -> None:
    """Clean up and clear all pending external subtitle sessions (used on shutdown/tests)."""
    with _PENDING_SUB_LOCK:
        while _PENDING_EXTERNAL_SUBS:
            _, entry = _PENDING_EXTERNAL_SUBS.popitem(last=False)
            d = entry.get("dir")
            if d:
                shutil.rmtree(d, ignore_errors=True)


def _prune_pending_hardsub_files() -> None:
    now = time.time()
    for k in list(_PENDING_EXTERNAL_SUBS.keys()):
        if (now - float(_PENDING_EXTERNAL_SUBS[k].get("ts", 0.0))) > _PENDING_SUB_TTL:
            ent = _PENDING_EXTERNAL_SUBS.pop(k, None)
            if ent and ent.get("dir"):
                shutil.rmtree(ent["dir"], ignore_errors=True)
    _trim_pending_hardsub_files()


def _trim_pending_hardsub_files() -> None:
    while len(_PENDING_EXTERNAL_SUBS) > _PENDING_SUB_CAP:
        _, ent = _PENDING_EXTERNAL_SUBS.popitem(last=False)
        if ent and ent.get("dir"):
            shutil.rmtree(ent["dir"], ignore_errors=True)


def set_pending_hardsub_file(
    user_id: Any,
    chat_id: Any,
    sub_path: str,
    *,
    display_name: str = "",
    owned_dir: str | None = None,
) -> None:
    """Stage an external `.srt`/`.ass` subtitle for the user's next `/hardsub` video reply."""
    # Handlers stage and pop files in worker threads; keep the full
    # ownership transfer and cleanup serialized.
    with _PENDING_SUB_LOCK:
        _prune_pending_hardsub_files()
        key = (user_id, chat_id)
        old = _PENDING_EXTERNAL_SUBS.pop(key, None)
        if old and old.get("dir") and old.get("dir") != owned_dir:
            shutil.rmtree(old["dir"], ignore_errors=True)
        _PENDING_EXTERNAL_SUBS[key] = {
            "path": str(sub_path),
            "name": str(display_name or os.path.basename(sub_path)),
            "dir": str(owned_dir) if owned_dir else None,
            "ts": time.time(),
        }
        _PENDING_EXTERNAL_SUBS.move_to_end(key)
        _trim_pending_hardsub_files()


def pop_pending_hardsub_file(user_id: Any, chat_id: Any) -> dict[str, Any] | None:
    """Pop unexpired staged external subtitle file for `(user_id, chat_id)`, or None."""
    with _PENDING_SUB_LOCK:
        _prune_pending_hardsub_files()
        ent = _PENDING_EXTERNAL_SUBS.pop((user_id, chat_id), None)
        if not ent:
            return None
        if not os.path.isfile(str(ent.get("path") or "")):
            if ent.get("dir"):
                shutil.rmtree(ent["dir"], ignore_errors=True)
            return None
        return ent
