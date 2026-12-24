"""Command handlers for Stage 2 Zero-Touch Automation: `/autorule`, `/capfmt`, and `/cleanname`."""

from __future__ import annotations

from bot.utils.file_io import file_io
import re
import secrets
import time
from collections import OrderedDict

from bot.config import _bot
from bot.utils.backup_utils import change_config
from bot.utils.autorule_utils import (
    add_autorule,
    clear_autorules,
    delete_autorule,
    evaluate_autorules,
    extract_message_autorule_context,
    format_autorule_list_html,
    format_autorule_test_html,
    load_autorules,
)
from bot.utils.caption_template import (
    DEFAULT_SAMPLE_TEMPLATE,
    MAX_CAPTION_UTF16,
    SAMPLE_CAPTION_CONTEXT,
    SUPPORTED_TOKENS,
    build_caption_context,
    clean_filename,
    render_caption_template,
    utf16_len,
    validate_caption_template,
)
from bot.utils.msg_utils import (
    reply_message,
    try_delete,
    user_is_allowed,
    user_is_owner,
)
from bot.utils.preset_utils import get_preset
from bot.utils.ui_utils import html_escape


def _split_subcommand(args: str | None) -> tuple[str, str]:
    raw = str(args or "").strip()
    if not raw:
        return "", ""
    parts = re.split(r"\s+", raw, maxsplit=1)
    sub = parts[0].strip().lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    return sub, rest


async def autorule_cmd(event, args, client=None):
    """Manage declarative auto-routing rules (`/autorule`).

    Usage:
      `/autorule` or `/autorule list` — show ordered rules
      `/autorule add <matchers> -> <actions>` — append a rule
      `/autorule del <idx>` — delete rule by 1-based index
      `/autorule clear` — remove all rules
      `/autorule test` — reply to a video/file to preview matched rules & actions

    Matchers (AND-combined): `chat:<id>`, `re:<regex>`, `size>2.5G`, `height>=1080`, `dur>60m`,
      `vcodec:hevc,av1`, `acodec:opus,aac`, `kbps>4500`, `hdr:true|false`, `fps>50`,
      `channels>2`, `alang:jpn,eng`, `slang:ara` (or `*`)
    Actions: `preset=<name>`, `target=<spec>`, `spoiler=on|off`, `pri=high|low|normal`,
      `autocrop=on|off`, `tonemap=auto|hable|mobius|preserve|off`, `norm=on|off|-14|aac`,
      `hardsub=<lang|idx|off>`, `wm=on|off`, `fchannel=<chat_id|off>`, `skip=compact|copy`
    """
    sender_id = getattr(event, "sender_id", None)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    sub, rest = _split_subcommand(args)

    if sub == "category":
        if not user_is_owner(sender_id):
            return await try_delete(event)
        from bot.utils.content_classifier import category_command

        try:
            answer = category_command(rest)
        except (ValueError, KeyError) as exc:
            answer = str(exc)
        for start in range(0, len(answer), 3000):
            await reply_message(
                event, html_escape(answer[start : start + 3000]), parse_mode="html"
            )
        return None

    if sub in ("", "list", "ls", "show"):
        rules = await file_io(load_autorules)
        return await reply_message(
            event,
            format_autorule_list_html(rules),
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if sub == "preview":
        return await _preview_rule(event, sender_id, rest)

    if sub == "add":
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can add autorules.</b>", quote=True, parse_mode="html"
            )
        if not rest:
            return await reply_message(
                event,
                "<b>Usage:</b> <code>/autorule add &lt;matchers&gt; -&gt; &lt;actions&gt;</code>\n"
                "<b>Example:</b> <code>/autorule add chat:-100123 size&gt;2.5G -&gt; preset=anime10 target=tg2g spoiler=on</code>",
                quote=True,
                parse_mode="html",
            )
        try:
            idx, rule = await change_config("autorules", add_autorule, rest)
        except ValueError as exc:
            return await reply_message(
                event,
                f"<b>⚠️ Invalid Auto-Rule:</b> <code>{html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )
        warn_note = ""
        pre_nm = (rule.get("actions") or {}).get("preset")
        if pre_nm and get_preset(pre_nm) is None:
            warn_note = (
                f"\n<i>⚠️ Note: preset <code>{html_escape(pre_nm)}</code> is not saved yet — "
                f"create it with <code>/preset save {html_escape(pre_nm)} &lt;ffmpeg cmd&gt;</code>.</i>"
            )
        return await reply_message(
            event,
            f"<b>✅ Added Auto-Rule #{idx}</b>\n<code>{html_escape(rule['raw'])}</code>{warn_note}",
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if sub in ("del", "delete", "rm", "remove"):
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can delete autorules.</b>", quote=True, parse_mode="html"
            )
        if not rest or not rest.isdigit():
            return await reply_message(
                event,
                "<b>Usage:</b> <code>/autorule del &lt;idx&gt;</code> (1-based index from <code>/autorule list</code>).",
                quote=True,
                parse_mode="html",
            )
        try:
            removed = await change_config("autorules", delete_autorule, int(rest))
        except (IndexError, ValueError) as exc:
            return await reply_message(
                event,
                f"<b>⚠️ Could not delete rule:</b> <code>{html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )
        return await reply_message(
            event,
            f"<b>🗑 Deleted Auto-Rule #{int(rest)}</b>\n<code>{html_escape(removed.get('raw', ''))}</code>",
            quote=True,
            parse_mode="html",
        )

    if sub == "clear":
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can clear autorules.</b>", quote=True, parse_mode="html"
            )
        cnt = await change_config("autorules", clear_autorules)
        return await reply_message(
            event,
            f"<b>🧹 Cleared <code>{cnt}</code> auto-rule(s).</b>",
            quote=True,
            parse_mode="html",
        )

    if sub == "test":
        rep = None
        if getattr(event, "is_reply", False) and hasattr(event, "get_reply_message"):
            try:
                rep = await event.get_reply_message()
            except Exception:
                rep = None
        if rep is None and not rest:
            return await reply_message(
                event,
                "<b>Usage:</b> Reply to a video/file with <code>/autorule test</code> "
                "(or pass a sample filename: <code>/autorule test Movie.1080p.mkv</code>).",
                quote=True,
                parse_mode="html",
            )
        if rep is not None:
            ctx = extract_message_autorule_context(rep)
            # If the replied message came via Telethon and lacks a filename, check Pyrogram if available
            if not ctx.get("filename") and client is not None and hasattr(client, "get_messages"):
                try:
                    cid = ctx.get("chat_id") or getattr(event, "chat_id", None)
                    mid = getattr(rep, "id", None)
                    if cid is not None and mid is not None:
                        p_msg = await client.get_messages(cid, mid)
                        if p_msg and not getattr(p_msg, "empty", False):
                            ctx = extract_message_autorule_context(p_msg)
                except Exception:
                    pass
            if not ctx.get("filename") and rest:
                ctx["filename"] = rest
        else:
            ctx = {
                "chat_id": getattr(event, "chat_id", None),
                "forward_from_chat_id": None,
                "filename": rest,
                "size_bytes": 0,
                "height": None,
                "duration": None,
            }
        ev = evaluate_autorules(ctx, stage="all")
        return await reply_message(
            event,
            format_autorule_test_html(ctx, ev),
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    return await reply_message(
        event,
        "<b>❓ Unknown <code>/autorule</code> subcommand.</b>\n"
        "Use <code>/autorule list</code>, <code>/autorule add &lt;matchers&gt; -&gt; &lt;actions&gt;</code>, "
        "<code>/autorule del &lt;idx&gt;</code>, or <code>/autorule test</code>.",
        quote=True,
        parse_mode="html",
    )


def _get_latest_caption_preview_context() -> tuple[dict[str, str], str]:
    """Return `(context_dict, source_label)` preferring latest encode metadata over sample defaults."""
    last_ctx = getattr(_bot, "last_caption_context", None)
    if isinstance(last_ctx, dict) and any(str(v or "").strip() for v in last_ctx.values()):
        merged = dict(SAMPLE_CAPTION_CONTEXT)
        for k in SUPPORTED_TOKENS:
            if k in last_ctx:
                merged[k] = str(last_ctx.get(k) or "")
        return merged, "latest encode"

    hist = getattr(_bot, "encode_history", None)
    records = hist.get("records") if isinstance(hist, dict) else None
    if isinstance(records, list) and records and isinstance(records[-1], dict):
        from bot.utils.history_utils import _coerce_nonneg_float, _coerce_nonneg_int

        rec = records[-1]
        ctx = build_caption_context(
            filename=str(rec.get("name") or ""),
            output_filename=str(rec.get("name") or ""),
            out_profile={
                "height": _coerce_nonneg_int(rec.get("height")),
                "vcodec": str(rec.get("codec") or ""),
                "duration": _coerce_nonneg_float(rec.get("media_seconds")),
            },
            input_bytes=_coerce_nonneg_int(rec.get("input_bytes")),
            output_bytes=_coerce_nonneg_int(rec.get("output_bytes")),
            encode_seconds=_coerce_nonneg_float(rec.get("encode_seconds")),
            preset=str(rec.get("preset") or ""),
            decisions=rec, remuxed=bool(rec.get("remuxed")),
        )
        return ctx, "latest history record"

    return dict(SAMPLE_CAPTION_CONTEXT), "sample metadata"


async def capfmt_cmd(event, args, client=None):
    """Configure rich non-eval caption template engine (`/capfmt`).

    Usage:
      `/capfmt` or `/capfmt show` — show active template and available tokens
      `/capfmt set <template>` — save custom template (or reply to a multiline message)
      `/capfmt reset` — revert to default built-in captioner
      `/capfmt test [template]` — preview rendered caption & UTF-16 length
    """
    sender_id = getattr(event, "sender_id", None)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    from bot.workers.handlers.settings import persist_setting

    sub, rest = _split_subcommand(args)

    if sub in ("", "show", "status", "get"):
        active = str(getattr(_bot, "caption_template", "") or "").strip()
        toks_str = ", ".join(f"{{{t}}}" for t in SUPPORTED_TOKENS)
        if active:
            body = (
                "<b>📝 Caption Template (Custom Active)</b>\n"
                f"<pre><code>{html_escape(active)}</code></pre>\n"
            )
        else:
            body = (
                "<b>📝 Caption Template</b>\n"
                "• <b>Mode:</b> <code>Default built-in captioner</code>\n\n"
                "<b>Starter Template:</b>\n"
                f"<pre><code>{html_escape(DEFAULT_SAMPLE_TEMPLATE)}</code></pre>\n"
            )
        body += (
            f"<b>Tokens:</b> <code>{html_escape(toks_str)}</code>\n"
            "<b>Conditionals:</b> <code>{?season}S{season}{/season}</code> (works with any token; omits empty sections)\n"
            "<i>Use <code>/capfmt set &lt;template&gt;</code>, <code>/capfmt test</code>, or <code>/capfmt reset</code>.</i>"
        )
        return await reply_message(event, body, quote=True, parse_mode="html", disable_preview=True)

    if sub == "set":
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can change the caption template.</b>", quote=True, parse_mode="html"
            )
        tmpl = rest
        if not tmpl and getattr(event, "is_reply", False) and hasattr(event, "get_reply_message"):
            try:
                rep = await event.get_reply_message()
                tmpl = str(getattr(rep, "raw_text", None) or getattr(rep, "text", None) or "").strip()
            except Exception:
                tmpl = ""
        if not tmpl:
            return await reply_message(
                event,
                "<b>Usage:</b> <code>/capfmt set &lt;template&gt;</code> (or reply to a template message).",
                quote=True,
                parse_mode="html",
            )
        if "\n" not in tmpl and "\\n" in tmpl:
            tmpl = tmpl.replace("\\n", "\n")

        ok, unknown, err = validate_caption_template(tmpl)
        if not ok:
            return await reply_message(
                event,
                f"<b>⚠️ Invalid Template:</b> <code>{html_escape(str(err))}</code>",
                quote=True,
                parse_mode="html",
            )
        try:
            saved = await persist_setting("caption_template", tmpl)
        except ValueError as exc:
            return await reply_message(
                event,
                f"<b>⚠️ Could not save template:</b> <code>{html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )
        ctx, _ = _get_latest_caption_preview_context()
        preview = render_caption_template(saved, ctx)
        unk_note = (
            f"\n<i>⚠️ Unknown token(s) left literal: <code>{html_escape(', '.join(unknown))}</code></i>"
            if unknown
            else ""
        )
        return await reply_message(
            event,
            f"<b>✅ Caption Template Saved</b> (persisted across restarts){unk_note}\n\n"
            f"<b>Preview ({utf16_len(preview)}/{MAX_CAPTION_UTF16} UTF-16):</b>\n"
            f"<pre><code>{html_escape(preview)}</code></pre>",
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if sub in ("reset", "clear", "off", "default"):
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can reset the caption template.</b>", quote=True, parse_mode="html"
            )
        await persist_setting("caption_template", "")
        return await reply_message(
            event,
            "<b>♻️ Caption Template Reset</b>\n<i>Reverted to default built-in captioner.</i>",
            quote=True,
            parse_mode="html",
        )

    if sub == "test":
        tmpl = rest
        if tmpl and "\n" not in tmpl and "\\n" in tmpl:
            tmpl = tmpl.replace("\\n", "\n")
        if tmpl:
            ok, _, err = validate_caption_template(tmpl)
            if not ok:
                return await reply_message(
                    event,
                    f"<b>⚠️ Invalid Template:</b> <code>{html_escape(str(err))}</code>",
                    quote=True,
                    parse_mode="html",
                )
            tmpl_lbl = "inline template"
        else:
            active = str(getattr(_bot, "caption_template", "") or "").strip()
            if active:
                tmpl = active
                tmpl_lbl = "active custom template"
            else:
                tmpl = DEFAULT_SAMPLE_TEMPLATE
                tmpl_lbl = "starter sample template (no custom template set)"

        ctx, src_lbl = _get_latest_caption_preview_context()
        rendered = render_caption_template(tmpl, ctx)
        return await reply_message(
            event,
            f"<b>🧪 Caption Preview</b> (<i>{html_escape(tmpl_lbl)}</i> · <i>{html_escape(src_lbl)}</i>)\n"
            f"• <b>Length:</b> <code>{utf16_len(rendered)} / {MAX_CAPTION_UTF16}</code> UTF-16 code units\n\n"
            f"<pre><code>{html_escape(rendered)}</code></pre>",
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    return await reply_message(
        event,
        "<b>❓ Unknown <code>/capfmt</code> subcommand.</b>\n"
        "Use <code>/capfmt show</code>, <code>/capfmt set &lt;template&gt;</code>, "
        "<code>/capfmt reset</code>, or <code>/capfmt test</code>.",
        quote=True,
        parse_mode="html",
    )


async def cleanname_cmd(event, args, client=None):
    """Toggle Smart Filename Cleaner (`/cleanname on|off|test <name>`).

    Strips website prefixes (`www.Site.com -`, `Free at ...`, `@channel -`),
    mismatched codec tags (`x264`/`h264` when re-encoding to HEVC), and noisy dots/underscores.
    """
    sender_id = getattr(event, "sender_id", None)
    if not user_is_owner(sender_id):
        return await try_delete(event)

    from bot.workers.handlers.settings import persist_setting

    sub, rest = _split_subcommand(args)

    if sub in ("on", "true", "1", "enable"):
        await persist_setting("clean_filename_enabled", True)
        return await reply_message(
            event,
            "<b>✨ Smart Filename Cleaner:</b> <code>🟢 ON</code>\n"
            "<i>Incoming filenames will be cleaned of website prefixes, channel tags, mismatched codecs, and noisy delimiters.</i>",
            quote=True,
            parse_mode="html",
        )

    if sub in ("off", "false", "0", "disable"):
        await persist_setting("clean_filename_enabled", False)
        return await reply_message(
            event,
            "<b>✨ Smart Filename Cleaner:</b> <code>🔴 OFF</code>\n"
            "<i>Original filenames will be passed unchanged to the parser.</i>",
            quote=True,
            parse_mode="html",
        )

    if sub == "test" and rest:
        cleaned = clean_filename(rest, target_vcodec="hevc")
        return await reply_message(
            event,
            "<b>🧪 Smart Filename Cleaner Preview</b>\n"
            f"• <b>Before:</b> <code>{html_escape(rest)}</code>\n"
            f"• <b>After (HEVC):</b> <code>{html_escape(cleaned)}</code>",
            quote=True,
            parse_mode="html",
        )

    cur = bool(getattr(_bot, "clean_filename_enabled", False))
    sample_in = "www.Site.com - Free at Hub - Cool.Show.S01E02.1080p.x264.mkv"
    sample_out = clean_filename(sample_in, target_vcodec="hevc")
    return await reply_message(
        event,
        f"<b>✨ Smart Filename Cleaner:</b> <code>{'🟢 ON' if cur else '🔴 OFF'}</code>\n"
        f"• <b>Example:</b> <code>{html_escape(sample_in)}</code>\n"
        f"  → <code>{html_escape(sample_out)}</code>\n\n"
        "<b>Usage:</b> <code>/cleanname on|off</code> · <code>/cleanname test &lt;filename&gt;</code>",
        quote=True,
        parse_mode="html",
    )


_RULE_PROPOSALS = OrderedDict()


async def _preview_rule(event, owner, spec):
    from bot import queue_lock
    from bot.utils.autorule_utils import (
        autorule_revision,
        extract_profile_autorule_fields,
        parse_autorule_spec,
        preview_autorule_impact,
    )
    from bot.utils.bot_utils import encode_info
    from bot.utils.ui_utils import ui_button
    from bot.workers.auto.pipeline import upload_pipeline

    if not user_is_owner(owner):
        return await reply_message(event, "Only the owner can preview proposed rules.")
    try:
        rule = parse_autorule_spec(spec)
    except ValueError as exc:
        return await reply_message(event, html_escape(str(exc)), parse_mode="html")
    rules = await file_io(load_autorules)
    async with queue_lock:
        rows = []
        for qid, entry in _bot.queue.items():
            if qid == encode_info.queue_id or upload_pipeline.is_in_flight(qid):
                continue
            row = dict(_bot.queue_meta.get(qid) or {})
            profile = row.get("probe") or row.get("media_profile")
            if isinstance(profile, dict):
                row.update(extract_profile_autorule_fields(profile))
            row.update(filename=entry[0], chat_id=row.get("source_chat_id", qid[0]),
                       duration=row.get("duration") or row.get("media_seconds"))
            if rule["matchers"].get("category") and not row.get("category"):
                from bot.utils.content_classifier import classify

                kind, _ = classify(
                    entry[0], profile or {}, overrides=_bot.classifier_overrides
                )
                visual_nsfw = (_bot.content_classifier_mode != "off"
                               and getattr(_bot, "nsfw_visual_mode", "off") != "off")
                if kind == "nsfw" or (not visual_nsfw and (kind != "general" or (
                    profile and (_bot.content_classifier_mode == "off" or not _bot.classifier_visual_probe)
                ))):
                    row["category"] = kind
            rows.append(row)
    result = preview_autorule_impact([*rules, rule], rules, rows)
    token = secrets.token_hex(8)
    _RULE_PROPOSALS[token] = (owner, time.monotonic() + 600, spec, autorule_revision(rules))
    while len(_RULE_PROPOSALS) > 64:
        _RULE_PROPOSALS.popitem(last=False)
    counts = ", ".join(f"{key} {value}" for key, value in result["field_counts"].items())
    lines = [
        "<b>Autorule impact preview</b>",
        (f"Scanned {len(rows)} · Changed {len(result['changed_items'])} · "
         f"Needs probe {result['needs_probe_count']} · Unchanged {result['unchanged_count']}"),
        html_escape(counts),
        "Applying adds the rule. Existing saved queue overrides are preserved.",
    ]
    if rule["matchers"].get("category"):
        known = sum(row.get("category") in rule["matchers"]["category"] for row in rows)
        pending = sum(not row.get("category") for row in rows)
        visual = _bot.content_classifier_mode != "off" and (
            _bot.classifier_visual_probe or getattr(_bot, "nsfw_visual_mode", "off") != "off"
        )
        lines.append(
            f"Metadata/cached category matches {known} · Pending {'visual probe' if visual else 'metadata'} {pending}"
        )
    for row in result["samples"]:
        detail = ", ".join(f"{key} {old} → {new}" for key, (old, new) in row["fields"].items())
        lines.append(html_escape(f"{row['filename'][:90]} · {detail[:240]}"))
    return await reply_message(
        event, "\n".join(lines), parse_mode="html",
        buttons=[[ui_button("✅ Apply Rule", data=f"ar_apply_{token}"),
                  ui_button("✖ Cancel", data=f"ar_cancel_{token}")]],
    )


async def autorule_preview_callback(client, query):
    from bot.utils.autorule_utils import apply_autorule_proposal
    from bot.utils.callback_protocol import (
        extract_callback_identity,
        safe_callback_answer,
    )
    from bot.utils.msg_utils import edit_message

    user, _, _, data = extract_callback_identity(query)
    if not user_is_owner(user):
        return await safe_callback_answer(query, "Only the owner can apply or cancel rules.", show_alert=True)
    parts = data.split("_", 2) if isinstance(data, str) else []
    if len(parts) != 3 or parts[0] != "ar" or parts[1] not in ("apply", "cancel") or not parts[2]:
        return await safe_callback_answer(query, "Unknown proposal action.", show_alert=True)
    _, action, token = parts
    entry = _RULE_PROPOSALS.get(token)
    if not entry or entry[0] != user or entry[1] < time.monotonic():
        return await safe_callback_answer(query, "Proposal expired or belongs to another owner.", show_alert=True)
    del _RULE_PROPOSALS[token]
    if action == "apply":
        try:
            applied, = await change_config("autorules", lambda: (apply_autorule_proposal(entry[2], entry[3]),))
            status = "Rule applied." if applied else "Rules changed. Preview again."
        except (ValueError, OSError):
            status = "Rule could not be saved. Preview again."
    else:
        status = "Proposal cancelled."
    await safe_callback_answer(query, status)
    await edit_message(query, status, buttons=[], force=True, min_interval=0)
