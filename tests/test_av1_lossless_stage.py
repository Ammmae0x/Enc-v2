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


def framehash(*, altered=None, pts_offset=0, fps=30, cadence_rate=None):
    clock = Fraction(*(cadence_rate or (fps, 1)))
    rows = ["#format: frame checksums", "#hash: SHA256", "#tb 0: 1/1000",
            "#media_type 0: video", "#codec_id 0: rawvideo", "#dimensions 0: 1280x720", "#sar 0: 1/1"]
    for frame in range(fps * 4):
        pts = pts_offset + round(frame * 1000 / clock)
        digest = ("b" if frame == altered else "a") * 64
        rows.append(f"0, {pts}, {pts}, {round(1000 / clock)}, 2764800, {digest}")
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


def test_25fps_witness_requires_exact_100_rows_and_40ms_cadence():
    text = framehash(fps=25)
    points = verify_hd_stage_hashes(text, framehash(fps=25, pts_offset=500), fps=25)
    assert len(points) == 100 and points[1] == Fraction(1, 25)
    argv = hd_lossless_stage_argv("source", "stage", "hash", 4, fps=25)
    assert argv[argv.index("-g") + 1] == "100"
    with pytest.raises(ValueError):
        verify_hd_stage_hashes(text, framehash(fps=30), fps=25)
    with pytest.raises(ValueError):
        verify_hd_stage_hashes(text, text.replace("0, 40, 40,", "0, 41, 41,", 1)
                              .replace("0, 80, 80,", "0, 83, 83,", 1), fps=25)


@pytest.mark.parametrize("fps", [24, 29.97, 30.0, True, 60])
def test_stage_witness_rejects_unmeasured_clocks(fps):
    with pytest.raises(ValueError, match="Unmeasured"):
        hd_lossless_stage_argv("source", "stage", "hash", 4, fps=fps)
    with pytest.raises(ValueError, match="Unmeasured"):
        parse_hd_stage_hash(framehash(), fps=fps)


def test_25fps_measured_source_needs_both_exact_clock_fields():
    p = measured_source()
    p.update(fps=25, r_frame_rate="25/1", avg_frame_rate="25/1")
    assert not measured_hd_stage_source(p)  # raw stream still reports 30/1
    p["video_streams"][0].update(r_frame_rate="25/1", avg_frame_rate="25/1")
    assert measured_hd_stage_source(p)
    p["video_streams"][0]["avg_frame_rate"] = "25000/1001"
    assert not measured_hd_stage_source(p)


def test_fractional_stage_clock_requires_all_120_aligned_frames():
    rate = (30000, 1001)
    text = framehash(cadence_rate=rate)
    result = verify_hd_stage_hashes(text, framehash(pts_offset=500, cadence_rate=rate),
                                    fps=30, cadence_rate=rate)
    assert len(result) == 120 and result[1] == Fraction(33, 1000)
    argv = hd_lossless_stage_argv("source", "stage", "hash", 4, fps=30, cadence_rate=rate)
    assert argv[argv.index("-g") + 1] == "120"
    with pytest.raises(ValueError):
        verify_hd_stage_hashes(text, framehash(), fps=30, cadence_rate=rate)
    with pytest.raises(ValueError):
        verify_hd_stage_hashes(text, text, fps=30)


@pytest.mark.parametrize(("fps", "clock"), [
    (25, (30000, 1001)), (30, (30000, 1000)), (30, [30000, 1001]), (30, (30000.0, 1001)),
])
def test_fractional_stage_rejects_unmeasured_ratio(fps, clock):
    with pytest.raises(ValueError, match="Unmeasured"):
        parse_hd_stage_hash(framehash(), fps=fps, cadence_rate=clock)


def test_exact_fractional_source_requires_matching_raw_and_normalized_clocks():
    p = measured_source()
    rate = "30000/1001"
    p.update(fps=30000 / 1001, r_frame_rate=rate, avg_frame_rate=rate)
    assert not measured_hd_stage_source(p)
    p["video_streams"][0].update(r_frame_rate=rate, avg_frame_rate=rate)
    assert measured_hd_stage_source(p)
    p["avg_frame_rate"] = "30/1"
    assert not measured_hd_stage_source(p)


def test_portrait_stage_frame_hash_requires_exact_geometry_sar_and_raw_bytes():
    text = framehash().replace("1280x720", "406x720").replace("#sar 0: 1/1", "#sar 0: 405/406")
    text = text.replace("2764800", str(406 * 720 * 3))
    assert len(parse_hd_stage_hash(text, dims=(406, 720))) == 120
    assert len(verify_hd_stage_hashes(text, text, dims=(406, 720))) == 120
    with pytest.raises(ValueError):
        parse_hd_stage_hash(text)
    for changed in (text.replace("405/406", "1/1"), text.replace("406x720", "404x720"),
                    text.replace(str(406 * 720 * 3), "2764800")):
        with pytest.raises(ValueError):
            verify_hd_stage_hashes(text, changed, dims=(406, 720))
    with pytest.raises(ValueError, match="Unmeasured HD stage geometry"):
        hd_lossless_stage_argv("source", "stage", "hash", 4, fps=25, dims=(404, 720))


def test_portrait_source_eligibility_requires_measured_clock_and_square_pixels():
    p = measured_source()
    p.update(width=1080, height=1920)
    p["video_streams"][0].update(width=1080, height=1920)
    assert measured_hd_stage_source(p)
    p["video_streams"][0]["sample_aspect_ratio"] = "405:406"
    assert not measured_hd_stage_source(p)
    p["video_streams"][0]["sample_aspect_ratio"] = "1:1"
    rate = "30000/1001"
    p.update(fps=30000 / 1001, r_frame_rate=rate, avg_frame_rate=rate)
    assert not measured_hd_stage_source(p)
    p["video_streams"][0].update(r_frame_rate=rate, avg_frame_rate=rate)
    assert measured_hd_stage_source(p)
    p["video_streams"][0]["avg_frame_rate"] = "30/1"
    assert not measured_hd_stage_source(p)
    p.update(fps=25, r_frame_rate="25/1", avg_frame_rate="25/1")
    assert not measured_hd_stage_source(p)
    p["video_streams"][0].update(r_frame_rate="25/1", avg_frame_rate="25/1")
    assert measured_hd_stage_source(p)
    p["video_streams"][0]["avg_frame_rate"] = "30/1"
    assert not measured_hd_stage_source(p)
    p.update(fps=24, r_frame_rate="24/1", avg_frame_rate="24/1")
    p["video_streams"][0].update(r_frame_rate="24/1", avg_frame_rate="24/1")
    assert not measured_hd_stage_source(p)


def test_fractional_portrait_stage_requires_exact_120_hashes_and_geometry():
    rate = (30000, 1001)
    def portrait(text):
        return (text.replace("1280x720", "406x720").replace("#sar 0: 1/1", "#sar 0: 405/406")
                .replace("2764800", str(406 * 720 * 3)))
    original = portrait(framehash(cadence_rate=rate))
    shifted = portrait(framehash(cadence_rate=rate, pts_offset=500))
    witness = verify_hd_stage_hashes(original, shifted, fps=30, cadence_rate=rate, dims=(406, 720))
    assert len(witness) == 120 and witness[1] == Fraction(33, 1000)
    with pytest.raises(ValueError):
        parse_hd_stage_hash(original, fps=30, dims=(406, 720))
    for wrong in (portrait(framehash()), shifted.replace("405/406", "1/1"), "\n".join(shifted.splitlines()[:-1])):
        with pytest.raises(ValueError):
            verify_hd_stage_hashes(original, wrong, fps=30, cadence_rate=rate, dims=(406, 720))


def test_integer_25_portrait_stage_requires_exact_100_rows_and_geometry():
    def portrait(text):
        return (text.replace("1280x720", "406x720").replace("#sar 0: 1/1", "#sar 0: 405/406")
                .replace("2764800", str(406 * 720 * 3)))
    original = portrait(framehash(fps=25))
    shifted = portrait(framehash(fps=25, pts_offset=200))
    witness = verify_hd_stage_hashes(original, shifted, fps=25, dims=(406, 720))
    assert len(witness) == 100 and witness[1] == Fraction(1, 25)
    argv = hd_lossless_stage_argv("source", "stage", "hash", 4, fps=25, dims=(406, 720))
    assert argv[argv.index("-g") + 1] == "100"
    for bad in (portrait(framehash(fps=30)), shifted.replace("405/406", "1/1"),
                "\n".join(shifted.splitlines()[:-1]), portrait(framehash(fps=25, altered=15))):
        with pytest.raises(ValueError):
            verify_hd_stage_hashes(original, bad, fps=25, dims=(406, 720))


@pytest.mark.parametrize(("fps", "rate", "expected"), [
    (30, "30/1", True), (25, "25/1", True),
    (30000 / 1001, "30000/1001", False), (24, "24/1", False),
])
def test_720x1280_stage_source_is_limited_to_exact_integer25_or30(fps, rate, expected):
    source = measured_source()
    source.update(width=720, height=1280, fps=fps, r_frame_rate=rate, avg_frame_rate=rate)
    source["video_streams"][0].update(width=720, height=1280, r_frame_rate=rate, avg_frame_rate=rate)
    assert measured_hd_stage_source(source) is expected
    source["video_streams"][0]["sample_aspect_ratio"] = "4:3"
    assert not measured_hd_stage_source(source)



@pytest.mark.parametrize(("fps", "rate", "expected"), [
    (30, "30/1", True), (25, "25/1", False),
    (30000 / 1001, "30000/1001", False), (24, "24/1", False),
])
def test_540x960_stage_is_measured_integer30_only(fps, rate, expected):
    source = measured_source()
    source.update(width=540, height=960, fps=fps, r_frame_rate=rate, avg_frame_rate=rate)
    source["video_streams"][0].update(width=540, height=960, r_frame_rate=rate, avg_frame_rate=rate)
    assert measured_hd_stage_source(source) is expected
    source["video_streams"][0]["sample_aspect_ratio"] = "4:3"
    assert not measured_hd_stage_source(source)
