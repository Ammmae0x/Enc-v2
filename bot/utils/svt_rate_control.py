"""Lossless SVT CRF parameter handling for explicit quality overrides.

A CRF in the SVT dictionary overrides FFmpeg's separate -crf option.
Preserve its position: SVT applies dictionary options sequentially and
moving CRF can reset earlier AQ/variance settings.
"""
from __future__ import annotations

import math
from collections.abc import Sequence


def _nested_crf_location(args: Sequence[str]) -> tuple[int, int, float] | None:
    groups = []
    found = []
    for index, token in enumerate(args):
        if token == "-svtav1-params":
            if index + 1 >= len(args):
                continue
            value_index = index + 1
            value = args[value_index]
            supported = True
        elif token.startswith(("-svtav1-params:", "-svtav1-params=")):
            # Per-stream and inline dictionaries are not handled by the
            # existing single-video template extractor; fail closed.
            value_index = index + 1
            if "=" in token:
                value = token.split("=", 1)[1]
            elif value_index < len(args):
                value = args[value_index]
            else:
                continue
            supported = False
        else:
            continue
        groups.append(index)
        for position, part in enumerate(value.split(":")):
            key, sep, raw = part.partition("=")
            if key.strip().lower() != "crf":
                continue
            if not sep or key != "crf" or not supported:
                raise ValueError("Unsupported SVT nested CRF option; use a single -svtav1-params dictionary")
            try:
                number = float(raw)
            except ValueError as exc:
                raise ValueError("Invalid SVT nested CRF") from exc
            if not math.isfinite(number) or not 0 <= number <= 63:
                raise ValueError("SVT nested CRF must be in 0..63")
            found.append((value_index, position, number))
    if not found:
        return None
    if len(groups) != 1 or len(found) != 1:
        raise ValueError("Ambiguous SVT nested CRF; use exactly one CRF and one dictionary")
    return found[0]


def svt_nested_crf(args: Sequence[str]) -> float | None:
    """Read effective CRF, quantized down to the pinned SVT quarter step."""
    location = _nested_crf_location(args)
    # SVT 4.3 reports and encodes at the lower quarter step (e.g. 33.3
    # is 33.25). Reading does not rewrite the caller's requested text.
    return math.floor(location[2] * 4) / 4 if location is not None else None


def rewrite_svt_nested_crf(args: Sequence[str], new_crf: float) -> list[str] | None:
    """Return a copy replacing only the nested CRF in its existing position.

    None means no nested CRF, rather than a reason to inject one. Ambiguous
    or malformed dictionaries cannot be safely sampled or overridden.
    """
    location = _nested_crf_location(args)
    if location is None:
        return None
    number = float(new_crf)
    if not math.isfinite(number) or not 0 <= number <= 63:
        raise ValueError("SVT nested CRF must be in 0..63")
    value_index, position, _ = location
    output = list(args)
    parts = output[value_index].split(":")
    parts[position] = f"crf={number:.10g}"
    output[value_index] = ":".join(parts)
    return output
