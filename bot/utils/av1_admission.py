"""Preflight for the measured unsafe native-UHD SVT-AV1 launch."""
from __future__ import annotations


def native_uhd_av1_block_reason(cmd, profile, memory):
    """Return a reason only for an identified native 4K 10-bit SVT launch.

    The Railway-pinned SVT-AV1 4.3 build exceeded 1.2 GiB process RSS at
    preset 6/8 even with LP1, low lookahead and 3 hierarchical levels. Do
    not infer output dimensions from complex/unknown filters or override
    custom encoder private parameters. This is a configuration preflight,
    not a report of an actual OOM.
    """
    if not isinstance(cmd, (list, tuple)) or not isinstance(profile, dict):
        return None
    if not isinstance(memory, dict) or not memory.get("explicit_limit"):
        return None
    if memory.get("source") not in ("cgroup_v1", "cgroup_v2"):
        return None
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if type(limit) is not int or not 0 < limit <= 1024**3:
        return None
    width, height = profile.get("width"), profile.get("height")
    if type(width) is not int or type(height) is not int or not (
        width >= 3840 and height >= 2160
    ):
        return None
    if not all(isinstance(t, str) for t in cmd) or cmd.count("-i") != 1:
        return None

    # Only protect the known native-resolution, single-video command;
    # a requested downscale remains eligible for the ordinary governor.
    after = cmd[cmd.index("-i") + 2:]
    if not after:
        return None

    def values(*flags):
        return [after[i + 1] for i in range(len(after) - 1) if after[i] in flags]

    if values("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") != ["libsvtav1"]:
        return None
    if values("-preset") not in (["6"], ["8"]) or values("-pix_fmt") != ["yuv420p10le"]:
        return None
    if any(t.startswith(("-preset:", "-preset=", "-pix_fmt:", "-pix_fmt=",
                         "-c:v=", "-codec:v=", "-vcodec=", "-c:v:1",
                         "-codec:v:1", "-filter_complex", "-lavfi", "-filter_script",
                         "-s:", "-s=", "-c=", "-codec="))
           or t in ("-s", "-c", "-codec", "-filter") or t.startswith("-filter=")
           for t in after):
        return None

    maps = values("-map")
    if maps and not any(m in ("0:V", "0:V:0", "0:v:0") for m in maps):
        return None
    if any(m not in ("0:V", "0:V:0", "0:v:0", "0:a?", "0:s?") for m in maps):
        return None

    filters = values("-vf", "-filter:v", "-filter:v:0")
    if len(filters) > 1 or any(
        t.startswith(("-vf=", "-vf:")) or (
            t.startswith("-filter:v") and t not in ("-filter:v", "-filter:v:0")
        ) for t in after
    ):
        return None
    if filters:
        from bot.utils.video_filters import _split_top_level_commas

        # These filters preserve the picture geometry; any scale/crop/
        # pad or unknown filter is deliberately left to its own policy.
        dimension_preserving = {"hqdn3d", "setsar", "setdar", "fps", "format", "setpts", "hflip", "vflip"}
        if not all(part.strip().partition("=")[0] in dimension_preserving
                   for part in _split_top_level_commas(filters[0])):
            return None

    svt_opts = values("-svtav1-params")
    if len(svt_opts) > 1 or any(t.startswith(("-svtav1-params:", "-svtav1-params=")) for t in after):
        return None
    if svt_opts:
        # Custom hierarchy/other private modes can materially change memory.
        # Retain unmeasured custom commands rather than guessing their cost.
        for part in svt_opts[0].split(":"):
            key, sep, value = part.partition("=")
            key = key.strip().lower().replace("_", "-")
            if not sep or not value.isdecimal() or len(value) > 4:
                return None
            n = int(value)
            if not ((key == "lp" and 0 <= n <= 6)
                    or (key == "lookahead" and n >= 8)
                    or (key == "hierarchical-levels" and 3 <= n <= 5)):
                return None

    return (
        "Native 4K 10-bit SVT-AV1 preset 6/8 exceeds the measured memory "
        "budget of a 1 GiB container. Choose a 720p AV1 preset "
        "(av1_railway720 or av1_railway720_hq) or a "
        "larger memory limit. No codec or resolution was changed."
    )
