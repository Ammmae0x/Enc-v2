"""Bounded, non-sensitive history projection for Auto-Sub decisions.

This is metadata only: neither requesting subtitles nor retaining a labelled
text track proves speech recognition accuracy or the provenance of its cues.
Legacy jobs without evidence remain unknown, not disabled.
"""

_MODES = ("off", "soft", "hard")
_PROFILES = ("standard", "low_ram", "ultra_low_ram")
_ORIGINS = ("job", "global", "default")
_ATTEMPTS = (
    "not_eligible", "no_audio", "audio_unverified", "skipped_stream_copy",
    "not_generated", "command_unchanged", "planned", "error",
)
_TAGS = ("matching_track_present", "tag_absent", "tag_mismatch", "ambiguous", "unverified")


def _allowed(value, choices):
    return value if type(value) is str and value in choices else None


def history_autosub_projection(record):
    """Expose only fixed labels; never leak paths, cue contents or raw options."""
    if not isinstance(record, dict):
        return {}
    policy = record.get("auto_sub_effective")
    attempt = record.get("auto_sub_attempt")
    policy_present = "auto_sub_effective" in record
    if not policy_present and "auto_sub_attempt" not in record:
        return {}
    mode = _allowed(policy.get("mode"), _MODES) if isinstance(policy, dict) else None
    origin = _allowed(policy.get("origin"), _ORIGINS) if isinstance(policy, dict) else None
    profile = _allowed(policy.get("profile"), _PROFILES) if isinstance(policy, dict) else None
    attempt_mode = _allowed(attempt.get("mode"), ("soft", "hard")) if isinstance(attempt, dict) else None
    attempt_profile = _allowed(attempt.get("profile"), _PROFILES) if isinstance(attempt, dict) else None

    # Pre-policy history can still contain a real opt-in attempt. Do not infer
    # the mode or origin of older jobs when neither record was retained.
    if not policy_present:
        mode, profile = attempt_mode, attempt_profile
    if policy_present and (mode is None or origin is None):
        return {"auto_sub": {"status": "unverified"}}
    if mode is None:
        return {"auto_sub": {"status": "unverified"}}
    summary = {"mode": mode, "status": "unverified"}
    if origin is not None:
        summary["origin"] = origin
    if mode == "off":
        if "auto_sub_attempt" not in record:
            summary["status"] = "off"
        return {"auto_sub": summary}
    if profile is not None:
        summary["profile"] = profile
    if mode != attempt_mode or profile is None or profile != attempt_profile:
        return {"auto_sub": summary}
    summary["status"] = _allowed(attempt.get("status"), _ATTEMPTS) or "unverified"
    if mode == "soft" and summary["status"] == "planned":
        summary["output_tag_status"] = _allowed(attempt.get("output_tag_status"), _TAGS) or "unverified"
    return {"auto_sub": summary}
