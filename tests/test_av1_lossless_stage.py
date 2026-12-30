"""Exact lossless HD staging witness: no partial or mismatched frames."""
from fractions import Fraction

import pytest

from bot.utils.av1_lossless_stage import (
    parse_hd_stage_hash,
    hd_lossless_stage_argv,
    hd_stage_decode_hash_argv,
    verify_hd_stage_hashes,
    MAX_STAGE_HASH_BYTES, MAX_STAGE_BYTES, read_stage_hash, measured_hd_stage_source,
)


def framehash(*, altered=None, pts_offset=0):
    rows = ["#format: frame checksums", "#hash: SHA256", "#tb 0: 1/1000",
            "#media_type 0: video", "#codec_id 0: rawvideo", "#dimensions 0: 1280x720", "#sar 0: 1/1"]
    for frame in range(120):
        pts = pts_offset + round(frame * 1000 / 30)
        digest = ("b" if frame == altered else "a") * 64
        rows.append(f"0, {pts}, {pts}, 33, 2764800, {digest}")
    return "\n".join(rows)


def test_same_pixels_and_normalized_pts_are_verified():
    original = framehash()
    assert len(parse_hd_stage_hash(original)) == 120
    assert parse_hd_stage_hash(original)[0] == (Fraction(0), "a" * 64)
    verify_hd_stage_hashes(original, framehash(pts_offset=500))


def test_one_different_pixel_hash_rejects_stage():
    with pytest.raises(ValueError, match="differ"):
        verify_hd_stage_hashes(framehash(), framehash(altered=57))


@pytest.mark.parametrize("malformed", [
    framehash().replace("SHA256", "MD5", 1),
    framehash().replace("#tb 0: 1/1000", "#tb 0: 1/0", 1),
    framehash().replace("2764800", "2764801", 1),
    framehash().replace("1280x720", "720x1280", 1),
    framehash().replace("#sar 0: 1/1", "#sar 0: 4/3", 1),
    framehash().replace("rawvideo", "h264", 1),
    framehash().replace("0, 33, 33,", "0, 43, 43,", 1),
    "\n".join(framehash().splitlines()[:-1]),
])
def test_incomplete_or_invalid_stage_witness_is_rejected(malformed):
    with pytest.raises(ValueError):
        parse_hd_stage_hash(malformed)


def test_source_hash_shares_fixed_filter_and_lossless_encoder():
    argv = hd_lossless_stage_argv("input", "stage", "source.sha256", 4)
    assert argv.count("-i") == 1 and argv[argv.index("-qp") + 1] == "0"
    assert argv[argv.index("-filter_complex") + 1].count("hqdn3d") == 1
    assert "split=2[v][pixels]" in argv[argv.index("-filter_complex") + 1]
    assert argv[-1] == "source.sha256" and argv.count("-t") == 2
    decoded = hd_stage_decode_hash_argv("stage", "decoded.sha256")
    assert decoded[-1] == "decoded.sha256"
    assert "-vf" not in decoded and decoded[decoded.index("-hash") + 1] == "sha256"



def test_file_read_and_muxer_bounds(tmp_path):
    path = tmp_path / "witness"
    path.write_text(framehash())
    assert read_stage_hash(path) == framehash()
    path.write_bytes(b"x" * (MAX_STAGE_HASH_BYTES + 1))
    with pytest.raises(ValueError, match="Oversized"):
        read_stage_hash(path)
    argv = hd_lossless_stage_argv("source", "stage", "raw", 4)
    assert argv[argv.index("-fs") + 1] == str(MAX_STAGE_BYTES)
    assert argv[-3:-1] == ["-fs", str(MAX_STAGE_HASH_BYTES)]


def measured_source():
    stream = {"width": 1920, "height": 1080, "codec_name": "h264",
              "pix_fmt": "yuv420p", "field_order": "progressive",
              "sample_aspect_ratio": "1:1", "color_range": "tv", "chroma_location": "left",
              "r_frame_rate": "30/1", "avg_frame_rate": "30/1", "disposition": {"attached_pic": 0}}
    return {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
            "fps": 30, "r_frame_rate": "30/1", "avg_frame_rate": "30/1", "video_streams": [stream]}


@pytest.mark.parametrize(("field", "value"), [
    ("width", 3840), ("height", 2160), ("chroma_location", "center"), ("chroma_location", None),
    ("field_order", "unknown"), ("field_order", "tt"), ("sample_aspect_ratio", "4:3"),
    ("color_range", "pc"), ("color_transfer", "smpte2084"), ("color_primaries", "bt709"),
    ("color_space", "bt709"), ("avg_frame_rate", "30000/1001"),
    ("disposition", {"attached_pic": 1}), ("disposition", None),
])
def test_measured_source_metadata_is_narrow(field, value):
    source = measured_source()
    assert measured_hd_stage_source(source)
    source["video_streams"][0][field] = value
    assert not measured_hd_stage_source(source)


def test_measured_source_rejects_other_video_tracks():
    p = measured_source()
    p["video_streams"].append(dict(p["video_streams"][0]))
    assert not measured_hd_stage_source(p)
