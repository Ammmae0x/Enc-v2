"""Implementation for ops history."""

from __future__ import annotations

from . import ops as facade


def _measured_saved_pct(in_b: int, out_b: int) -> float | None:
    if in_b <= 0 or out_b <= 0:
        return None
    try:
        return facade._finite_float((in_b - out_b) / in_b * 100.0)
    except OverflowError:
        return None


def _legacy_saved_pct(rec: dict[str, facade.Any]) -> float | None:
    reported = facade._finite_float(rec.get("saved_pct"))
    return reported if reported is not None and reported <= 100 else None


def _saved_pct(rec: dict[str, facade.Any]) -> float | None:
    measured = facade._measured_saved_pct(
        facade._nonneg_int(rec.get("input_bytes")), facade._nonneg_int(rec.get("output_bytes"))
    )
    return measured if measured is not None else facade._legacy_saved_pct(rec)


def _history_display_value(rec: dict[str, facade.Any], key: str) -> facade.Any:
    val = rec.get(key)
    if key == "saved_pct":
        measured = facade._measured_saved_pct(
            facade._nonneg_int(rec.get("input_bytes")), facade._nonneg_int(rec.get("output_bytes"))
        )
        return round(measured, 2) if measured is not None else facade._legacy_saved_pct(rec)
    if key in ("input_bytes", "output_bytes"):
        finite = facade._finite_float(val)
        if finite is None or finite < 0:
            return None
        try:
            return int(val)
        except (TypeError, ValueError, OverflowError):
            return None
    if key == "quality_local_below_threshold":
        return val if type(val) is bool else None
    if key in ("quality_sample_windows", "quality_low_window_count"):
        return val if type(val) is int and 0 <= val <= 3 else None
    if key in ("quality_warning_threshold", "quality_worst_ssim"):
        num = facade._finite_float(val)
        return num if num is not None and 0.0 <= num <= 1.0 else None
    if key in ("ssim", "psnr", "crf", "media_seconds", "encode_seconds"):
        num = facade._finite_float(val)
        if key in ("media_seconds", "encode_seconds") and num is not None and num < 0:
            return None
        return num
    if key == "timestamp":
        num = facade._finite_float(val)
        if num is not None:
            return num if num > 0 else None
        # Legacy naive ISO timestamps are interpreted in the configured display
        # timezone by sorting and daily aggregation. Make that timezone explicit
        # so a browser in another timezone (or a CSV reader) sees the same instant.
        if isinstance(val, str):
            try:
                dt = facade.datetime.fromisoformat(val.strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=facade.get_display_tz())
                stamp = dt.timestamp()
                if not facade.math.isfinite(stamp) or stamp <= 0:
                    return None
                # Browser ISO parsing requires minute-aligned UTC offsets.
                offset = dt.utcoffset()
                if offset is not None and offset.total_seconds() % 60:
                    dt = dt.astimezone(facade.UTC)
                return dt.isoformat()
            except (OSError, OverflowError, ValueError):
                return None
        return None
    return None if isinstance(val, float) and not facade.math.isfinite(val) else val


def _filter_sort_history(records: list[dict[str, facade.Any]], query) -> list[dict[str, facade.Any]]:
    term = query.get("q", "").strip().casefold()[:128]
    f_preset = query.get("preset", "").strip().casefold()[:64]
    f_codec = query.get("codec", "").strip().casefold()[:64]
    f_category = query.get("category", "").strip().casefold()[:64]
    sort_by = query.get("sort", "newest").strip().lower()

    matches = []
    for r in reversed(records):
        if not isinstance(r, dict):
            continue
        if term and not any(
            term in str(r.get(k) or "").casefold()
            for k in ("name", "preset", "category", "codec")
        ):
            continue
        if f_preset and str(r.get("preset") or "").strip().casefold() != f_preset:
            continue
        if f_codec and str(r.get("codec") or "").strip().casefold() != f_codec:
            continue
        if f_category and str(r.get("category") or "").strip().casefold() != f_category:
            continue
        matches.append(r)

    if sort_by == "saved_pct":
        def _saved_key(r):
            value = facade._saved_pct(r)
            # All measured/reported percentages are finite; a scalar
            # sentinel preserves missing-last and stable ties without one
            # tuple allocation for every retained history row.
            return value if value is not None else -facade.math.inf

        matches.sort(key=_saved_key, reverse=True)
    elif sort_by == "size":
        matches.sort(key=lambda r: facade._nonneg_int(r.get("input_bytes")), reverse=True)
    elif sort_by == "ssim":
        def _ssim_key(r):
            sv = facade._finite_float(r.get("ssim"))
            return sv if sv is not None else -facade.math.inf

        matches.sort(key=_ssim_key, reverse=True)
    else:
        tz = facade.get_display_tz()
        matches.sort(
            key=lambda r: facade.history_utils.parse_history_timestamp(r.get("timestamp"), tz=tz) or 0.0,
            reverse=True,
        )
    return matches


def _build_lifetime_summary(
    history: dict[str, facade.Any], records: list[dict[str, facade.Any]]
) -> dict[str, int]:
    # history_snapshot has already removed malformed rows.
    lr = history.get("lifetime_records") if isinstance(history.get("lifetime_records"), dict) else {}
    retained_count = len(records)
    raw_total_jobs = history.get("total_jobs")
    raw_total_in = history.get("total_input_bytes")
    raw_total_out = history.get("total_output_bytes")
    has_totals = (
        raw_total_jobs is not None
        or raw_total_in is not None
        or raw_total_out is not None
    )
    if has_totals:
        life_jobs = max(
            facade._nonneg_int(raw_total_jobs),
            facade._nonneg_int(lr.get("lifetime_jobs")),
            retained_count,
        )
        life_in = (
            facade._nonneg_int(raw_total_in)
            if raw_total_in is not None
            else facade._nonneg_int(lr.get("lifetime_in_bytes"))
        )
        life_out = (
            facade._nonneg_int(raw_total_out)
            if raw_total_out is not None
            else facade._nonneg_int(lr.get("lifetime_out_bytes"))
        )
    elif lr:
        life_jobs = max(facade._nonneg_int(lr.get("lifetime_jobs")), retained_count)
        life_in = facade._nonneg_int(lr.get("lifetime_in_bytes"))
        life_out = facade._nonneg_int(lr.get("lifetime_out_bytes"))
    else:
        life_jobs = retained_count
        life_in = 0
        life_out = 0
    if life_in == 0 and life_out == 0 and retained_count > 0:
        for row in records:
            life_in += facade._nonneg_int(row.get("input_bytes"))
            life_out += facade._nonneg_int(row.get("output_bytes"))
    return {
        "total_jobs": life_jobs,
        "total_input_bytes": life_in,
        "total_output_bytes": life_out,
        "total_saved_bytes": life_in - life_out,
        "retained_records": retained_count,
        "max_records": facade.history_utils.get_max_history_records(),
    }


def _csv_safe_cell(value: facade.Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not facade.math.isfinite(value):
            return ""
        return str(value)
    text = str(value)
    stripped = text.lstrip(facade._CSV_LEADING_STRIP)
    if (
        (text and text[0] in ("\t", "\r", "\n", "\x0b", "\x0c"))
        or (stripped and stripped[0] in facade._CSV_FORMULA_TRIGGERS)
    ):
        return "'" + text
    return text


def history_export_csv(query) -> tuple[bytes, str, int]:
    """Serialize all matching filtered history records to formula-safe UTF-8 CSV."""
    history = facade.history_utils.dashboard_history_snapshot()
    records = history["records"]
    matches = facade._filter_sort_history(records, query)
    # Encode CSV rows incrementally into the response buffer instead of
    # materializing one potentially widened Unicode string and then a second
    # complete UTF-8 payload. Keep the CSV dialect and cell projection intact.
    with facade.io.BytesIO() as buf, facade.io.TextIOWrapper(buf, encoding="utf-8", newline="") as text:
        writer = facade.csv.writer(text, lineterminator="\r\n", quoting=facade.csv.QUOTE_MINIMAL)
        writer.writerow(facade.HISTORY_CSV_COLUMNS)
        for rec in matches:
            row = []
            for col in facade.HISTORY_CSV_COLUMNS:
                row.append(facade._csv_safe_cell(facade._history_display_value(rec, col)))
            writer.writerow(row)
        text.flush()
        payload = buf.getvalue()
    filename = f"enc-v2-history-{facade.datetime.now(facade.UTC):%Y-%m-%d}.csv"
    return payload, filename, len(matches)


def _daily_completed(row: facade.Any) -> bool:
    """Match completed-history reporting; legacy rows need no status field."""
    return (
        isinstance(row, dict)
        and row.get("status", "completed") in ("completed", "success")
        and row.get("success") is not False
        and not row.get("quarantined")
    )


def _daily_utc_floor(oldest_day):
    # Every supported timezone offset is strictly less than 24 hours.
    # Values earlier than this conservative UTC floor cannot contribute
    # to the oldest displayed local day, even around a DST transition.
    return facade.datetime.combine(oldest_day, facade.datetime.min.time(), tzinfo=facade.UTC).timestamp() - 86400


def _overview_daily_signature(records, daily_meta, daily_history, *, utc_floor):
    """Identify only the fields that contribute to daily charts.

    Include the timestamp type (bool and int compare equal in Python).
    Unusual legacy objects fall back to the normal uncached path.
    """
    if len(records) > facade.history_utils.MAX_HISTORY_RECORDS_LIMIT:
        return None
    rows = []
    for row in records:
        if not facade._daily_completed(row):
            continue
        timestamp = row.get("timestamp")
        kind = type(timestamp)
        # Old numeric epochs need neither size normalization nor a cache-key
        # tuple. Keep all ambiguous/legacy timestamps and future-dated rows.
        if kind is int or kind is float:
            if timestamp < utc_floor:
                continue
        elif timestamp is not None and kind not in (str, bool):
            return None
        rows.append((
            kind, timestamp,
            facade._nonneg_int(row.get("input_bytes")), facade._nonneg_int(row.get("output_bytes")),
        ))
    try:
        rollups = facade.json.dumps((daily_meta, daily_history), separators=(",", ":")).encode()
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None
    return tuple(rows), facade.hashlib.sha256(rollups).digest()


def overview_daily_series(records, daily_meta=None, *, daily_history=None):
    """Reuse the shared 14-day chart across dashboard reads.

    A single bounded snapshot keeps only metric fields and derived buckets.
    Recompute on history or rollup changes, local day/timezone changes,
    backwards clock movement, or when a future-dated record becomes current.
    """
    now = facade.datetime.now(facade.get_display_tz())
    now_ts = now.timestamp()
    signature = facade._overview_daily_signature(
        records, daily_meta, daily_history,
        utc_floor=facade._daily_utc_floor(now.date() - facade.timedelta(days=13)),
    )
    if signature is None:
        return facade.daily_series(records, daily_meta, daily_history=daily_history, days=14, _now=now)
    key = (now.tzinfo, now.date(), signature)
    with facade._overview_daily_lock:
        cached = facade._overview_daily_cache
        if cached is not None and cached.key == key and cached.computed_at <= now_ts < cached.next_future:
            return [dict(row) for row in cached.series]
        future: list[float] = []
        series = facade.daily_series(
            records, daily_meta, daily_history=daily_history, days=14,
            _now=now, _next_future=future,
        )
        facade._overview_daily_cache = facade._OverviewDailyCache(
            key, now_ts, future[0] if future else facade.math.inf,
            tuple(dict(row) for row in series),
        )
        return series


def daily_series(
    records: list[dict[str, facade.Any]],
    daily_meta: facade.Any = None,
    *,
    daily_history: facade.Any = None,
    days: int = 14,
    _now: facade.datetime | None = None,
    _next_future: list[float] | None = None,
) -> list[dict[str, facade.Any]]:
    """Build an ordered `days`-length daily compression series ending today."""
    tz = _now.tzinfo if _now is not None else facade.get_display_tz()
    now = _now if _now is not None else facade.datetime.now(tz)
    today = now.date()
    end = now.timestamp()
    if days <= 0:
        return []
    oldest_day = today - facade.timedelta(days=days - 1)
    # Every Python timezone offset is strictly less than 24 hours. A record
    # earlier than this conservative UTC floor cannot be on any displayed
    # local day, including during a DST transition or a skipped local date.
    # Avoid doing a timezone conversion for every old retained history row.
    utc_floor = facade._daily_utc_floor(oldest_day)
    buckets: dict[str, dict[str, facade.Any]] = {}
    for offset in range(days - 1, -1, -1):
        d_str = (today - facade.timedelta(days=offset)).isoformat()
        buckets[d_str] = {
            "date": d_str,
            "input_bytes": 0,
            "output_bytes": 0,
            "saved_bytes": 0,
            "saved_gb": 0.0,
            "jobs": 0,
        }

    for rec in records:
        if not facade._daily_completed(rec):
            continue
        ts = facade.history_utils.parse_history_timestamp(rec.get("timestamp"), tz=tz)
        if ts is None or ts < utc_floor:
            continue
        if ts > end:
            if _next_future is not None and (not _next_future or ts < _next_future[0]):
                _next_future[:] = [ts]
            continue
        try:
            d_str = facade.datetime.fromtimestamp(ts, tz=tz).date().isoformat()
        except (OSError, OverflowError, ValueError):
            continue
        bucket = buckets.get(d_str)
        if bucket is None:
            continue
        bucket["input_bytes"] += facade._nonneg_int(rec.get("input_bytes"))
        bucket["output_bytes"] += facade._nonneg_int(rec.get("output_bytes"))
        bucket["jobs"] += 1

    saved_only: dict[str, tuple[int, int]] = {}

    def _merge_day(d_key: str, entry: dict[str, facade.Any]) -> None:
        bucket = buckets.get(d_key)
        if bucket is None:
            return
        d_in = facade._nonneg_int(entry.get("input_bytes"))
        d_out = facade._nonneg_int(entry.get("output_bytes"))
        d_saved = entry.get("saved_bytes")
        d_jobs = facade._nonneg_int(entry.get("jobs"))
        # A legacy row that only knows the savings must not invent an
        # original/output size or override actual byte totals.
        legacy_saved = facade._finite_float(d_saved)
        if d_in == 0 and d_out == 0:
            if legacy_saved:
                try:
                    saved_value = int(d_saved)
                except (TypeError, ValueError, OverflowError):
                    saved_value = int(legacy_saved)
                previous = saved_only.get(d_key)
                if saved_value and (previous is None or d_jobs >= previous[0]):
                    saved_only[d_key] = (d_jobs, saved_value)
        elif d_in > bucket["input_bytes"] or (
            d_in == bucket["input_bytes"]
            and (d_jobs > bucket["jobs"] or (not bucket["output_bytes"] and d_out > 0))
        ):
            bucket["input_bytes"] = d_in
            bucket["output_bytes"] = d_out
        bucket["jobs"] = max(bucket["jobs"], d_jobs)

    if isinstance(daily_history, dict):
        for d_key, entry in daily_history.items():
            if isinstance(entry, dict):
                _merge_day(str(d_key), entry)

    if isinstance(daily_meta, dict):
        if "midnight" in daily_meta:
            mid = facade.history_utils.parse_history_timestamp(daily_meta.get("midnight"), tz=tz)
            if mid is not None:
                try:
                    d_key = facade.datetime.fromtimestamp(mid, tz=tz).date().isoformat()
                    _merge_day(d_key, daily_meta)
                except (OSError, OverflowError, ValueError):
                    pass
        else:
            for d_key, entry in daily_meta.items():
                if isinstance(entry, dict):
                    _merge_day(str(d_key), entry)
    elif isinstance(daily_meta, list):
        for entry in daily_meta:
            if isinstance(entry, dict) and entry.get("date"):
                _merge_day(str(entry["date"]), entry)

    result = []
    for bucket in buckets.values():
        saved_b = bucket["input_bytes"] - bucket["output_bytes"]
        if not bucket["input_bytes"] and not bucket["output_bytes"] and bucket["date"] in saved_only:
            saved_b = saved_only[bucket["date"]][1]
            bucket["input_bytes"] = bucket["output_bytes"] = None
        bucket["saved_bytes"] = saved_b
        bucket["saved_gb"] = round(saved_b / 1e9, 3)
        result.append(bucket)
    return result


def today_summary(
    records: list[dict[str, facade.Any]],
    daily_meta: facade.Any = None,
    *,
    daily_history: facade.Any = None,
    today_bucket: dict[str, facade.Any] | None = None,
) -> dict[str, facade.Any]:
    # Use the exact same local-day aggregation as the chart. Overview already
    # computes that chart, so it passes the last bucket instead of rescanning.
    bucket = today_bucket if today_bucket is not None else facade.daily_series(
        records, daily_meta, daily_history=daily_history, days=1
    )[-1]
    in_b = bucket["input_bytes"]
    out_b = bucket["output_bytes"]
    saved_b = bucket["saved_bytes"]
    avg_pct = round(saved_b * 100.0 / in_b, 1) if in_b else None
    return {
        "jobs": bucket["jobs"],
        "input_bytes": in_b,
        "output_bytes": out_b,
        "saved_bytes": saved_b,
        "avg_savings_pct": avg_pct,
    }


def history_snapshot(query, history_keys: tuple[str, ...]) -> dict[str, facade.Any]:
    from bot.utils.autosub_receipt import history_autosub_projection

    from .media import history_has_original, history_id

    history = facade.history_utils.dashboard_history_snapshot()
    records = [row for row in history["records"] if isinstance(row, dict)]
    page = max(1, int(query.get("page", 1)))

    presets, codecs, categories = set(), set(), set()
    for row in records:
        if preset := str(row.get("preset") or "").strip():
            presets.add(preset)
        if codec := str(row.get("codec") or "").strip():
            codecs.add(codec)
        if category := str(row.get("category") or "").strip():
            categories.add(category)
    facets = {"presets": sorted(presets), "codecs": sorted(codecs), "categories": sorted(categories)}

    matches = facade._filter_sort_history(records, query)
    page_size = 50
    page = min(page, max(1, (len(matches) + page_size - 1) // page_size))

    # One normalization pass for the filtered summary. Keep the original
    # numeric semantics and list order for statistics.mean, including legacy rows.
    total_in = total_out = remux_count = fallback_count = 0
    measured_in = measured_out = measured_jobs = 0
    # Store numeric samples compactly while retaining statistics.mean's
    # original precision and rounding behavior for legacy reports.
    pct_vals, ssim_vals = facade.array("d"), facade.array("d")
    for row in matches:
        in_b = facade._nonneg_int(row.get("input_bytes"))
        out_b = facade._nonneg_int(row.get("output_bytes"))
        total_in += in_b
        total_out += out_b
        # A completed video should have positive input and output sizes. Legacy
        # missing/zero fields cannot establish a real storage saving or growth.
        if in_b > 0 and out_b > 0:
            measured_jobs += 1
            measured_in += in_b
            measured_out += out_b
        pct = facade._measured_saved_pct(in_b, out_b)
        if pct is None:
            pct = facade._legacy_saved_pct(row)
        if pct is not None:
            pct_vals.append(pct)
        if (ssim := facade._finite_float(row.get("ssim"))) is not None:
            ssim_vals.append(ssim)
        remux_count += bool(row.get("remuxed"))
        fallback_count += bool(row.get("fallback"))
    total_saved = total_in - total_out
    summary = {
        "total_jobs": len(matches),
        "total_input_gb": round(total_in / 1e9, 3),
        "total_output_gb": round(total_out / 1e9, 3),
        "total_saved_gb": round(total_saved / 1e9, 3),
        "total_input_bytes": total_in,
        "total_output_bytes": total_out,
        "total_saved_bytes": total_saved,
        "measured_size_jobs": measured_jobs,
        "measured_input_bytes": measured_in if measured_jobs else None,
        "measured_output_bytes": measured_out if measured_jobs else None,
        "measured_saved_bytes": measured_in - measured_out if measured_jobs else None,
        "avg_savings_pct": round(facade.mean(pct_vals), 1) if pct_vals else None,
        "avg_ssim": round(facade.mean(ssim_vals), 4) if ssim_vals else None,
        "remux_count": remux_count,
        "fallback_count": fallback_count,
    }

    return {
        "total": len(matches),
        "page": page,
        "items": [
            {
                k: facade._history_display_value(r, k) for k in history_keys
            } | {"history_id": history_id(r), "has_original_source": history_has_original(r)}
            | history_autosub_projection(r)
            for r in matches[(page - 1) * page_size : page * page_size]
        ],
        "summary": summary,
        "wrapped_report_enabled": bool(getattr(facade._bot, "wrapped_report_enabled", getattr(facade.conf, "wrapped_report_enabled", False))),
        "job_timeline_enabled": bool(getattr(facade._bot, "job_timeline_enabled", getattr(facade.conf, "job_timeline_enabled", False))),
        "storyboard_enabled": bool(getattr(facade._bot, "storyboard_enabled", getattr(facade.conf, "storyboard_enabled", False))),
        "lifetime": facade._build_lifetime_summary(history, records),
        "daily": facade.overview_daily_series(
            records,
            history.get("daily"),
            daily_history=history.get("daily_history"),
        ),
        "facets": facets,
    }
