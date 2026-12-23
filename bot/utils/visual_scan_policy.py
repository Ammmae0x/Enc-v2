"""Pure visual scan rules shared by the bot and offline evaluator.

This module intentionally has no bot imports or runtime side effects.
"""
import math


def sample_plan(start, duration, width, height, mode, *, frame_count=None):
    if not math.isfinite(duration) or duration <= 0:
        return [], 0
    pixels = width * height
    if min(width, height) <= 0 or pixels > 4096 * 2160:
        return [], 0
    # Larger decoder surfaces need a distinct cap and more cgroup headroom.
    cap = 384 if pixels <= 1920 * 1080 else 768
    count = 16 if mode == "thorough" else 8
    count = min(count, max(1, math.ceil(duration * 4)))
    # A single-frame clip may have no picture after its first presentation
    # timestamp. Seeking to the midpoint then produces an empty decode.
    if count == 1 or (type(frame_count) is int and frame_count == 1) or frame_count == "1":
        return [start], cap
    return [start + duration * (i + 0.5) / count for i in range(count)], cap


def valid_scores(scores):
    return (isinstance(scores, list) and 0 < len(scores) <= 16
            and all(type(v) in (int, float) and 0 <= v <= 1 for v in scores))


def positive_score(scores):
    if not valid_scores(scores):
        return None
    highest = float(max(scores))
    # Conservative single-frame signal or corroboration across sampled frames.
    if highest >= 0.85 or sum(v >= 0.65 for v in scores) >= 2:
        return highest
    return None


def verdict(scores, planned):
    if not valid_scores(scores) or len(scores) > planned:
        return "unavailable"
    if positive_score(scores) is not None:
        return "flagged"
    # Affirmative partial evidence is usable; an incomplete negative is not.
    return "no_flag" if len(scores) == planned else "unavailable"
