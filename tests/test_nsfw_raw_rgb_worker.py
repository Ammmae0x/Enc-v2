"""Direct RGB sampling avoids the native PNG image path in the model worker."""
import builtins
import json
import shutil
import subprocess
import time
from unittest.mock import Mock

import pytest

from bot.utils import nsfw_visual, nsfw_visual_worker as worker


def test_raw_signature_and_preprocessing_do_not_require_pillow(monkeypatch):
    np = pytest.importorskip("numpy")
    original = builtins.__import__

    def forbidden(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("synthetic unavailable native image dependency")
        return original(name, *args, **kwargs)

    # Signature and model input require only fixed-length RGB bytes.
    monkeypatch.setattr(builtins, "__import__", forbidden)
    frame = bytes((255, 7, 3)) * (worker.FRAME_SIDE ** 2)
    assert worker._frame_signature(frame)
    assert worker._frame_signature(bytes(worker.FRAME_BYTES)) is None
    assert worker._frame_signature(frame[:-1]) is None
    session = Mock()
    session.run.return_value = [np.array([[.01, .98, .01]], dtype=np.float32)]
    scores, errors = worker._score_frames(session, [frame, frame[:-1]], time.monotonic() + 2)
    assert scores == pytest.approx([.98])
    assert errors == 0
    pixels = session.run.call_args.args[1]["image"]
    assert pixels.shape == (1, 3, 224, 224)
    assert pixels.dtype == np.float32
    assert pixels[0, :, 100, 100].tolist() == [255, 7, 3]


def test_raw_worker_decoder_matches_lossless_png_pixels(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    from PIL import Image
    import io

    src = tmp_path / "vertical.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=240x320:r=12:d=1", "-c:v", "libx264", "-threads", "1",
                    str(src)], check=True, timeout=20)
    stamp = .5
    raw = worker._decode_frame(str(src), stamp, time.monotonic() + 10)
    assert len(raw) == worker.FRAME_BYTES
    png = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-threads", "1", "-filter_threads", "1", "-ss", str(stamp), "-i", str(src),
        "-map", "0:V:0", "-frames:v", "1", "-vf", "scale=224:224",
        "-threads", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1",
    ], timeout=10)
    with Image.open(io.BytesIO(png)) as image:
        assert raw == image.convert("RGB").tobytes()


def test_failure_details_are_controlled_and_do_not_include_source(monkeypatch):
    monkeypatch.setattr(worker, "_phase", "frame_extract")
    details = worker._failure_details(MemoryError("private-name.mp4"))
    assert details == {"failure": "worker", "stage": "frame_extract", "error_kind": "memory", "errno": None}
    assert "private-name" not in json.dumps(details)
    assert worker._failure_details(OSError(12, "private-file"))["errno"] == 12


async def test_parent_reports_controlled_stage_and_errno(tmp_path, monkeypatch, caplog):
    script = tmp_path / "worker.py"
    script.write_text("print('{\"failure\":\"worker\",\"stage\":\"frame_extract\",\"error_kind\":\"os\",\"errno\":12}')\nraise SystemExit(1)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    assert await nsfw_visual._run_worker("private-movie", [0.5], 384) is None
    assert "reason=worker stage=frame_extract error=os errno=12" in caplog.text
    assert "private-movie" not in caplog.text



def test_partial_decode_survives_memory_error(monkeypatch):
    rgb = bytes((17, 20, 30)) * (worker.FRAME_SIDE ** 2)
    decode = Mock(side_effect=[rgb, rgb, MemoryError("synthetic allocation")])
    monkeypatch.setattr(worker, "_decode_frame", decode)
    result = worker._extract("synthetic", list(range(8)), time.monotonic() + 10)
    assert result == [rgb, rgb]
    assert decode.call_count == 3
    decode.reset_mock(side_effect=True)
    decode.side_effect = MemoryError("synthetic first allocation")
    with pytest.raises(MemoryError):
        worker._extract("synthetic", list(range(8)), time.monotonic() + 10)


def test_exact_duplicate_frames_reuse_only_successful_inference():
    np = pytest.importorskip("numpy")
    first = bytes((20, 40, 60)) * (worker.FRAME_SIDE ** 2)
    second = bytes((80, 90, 100)) * (worker.FRAME_SIDE ** 2)
    copied = bytes(bytearray(first))
    assert copied == first and copied is not first
    session = Mock()
    session.run.side_effect = [
        [np.array([[.01, .20, .79]], dtype=np.float32)],
        [np.array([[.01, .70, .29]], dtype=np.float32)],
    ]
    scores, errors = worker._score_frames(session, [first, second, copied, second], time.monotonic() + 2)
    assert scores == pytest.approx([.20, .70, .20, .70])
    assert errors == 0
    assert session.run.call_count == 2


def test_duplicate_frame_inference_failure_is_not_cached():
    np = pytest.importorskip("numpy")
    frame = bytes((40, 0, 90)) * (worker.FRAME_SIDE ** 2)
    session = Mock()
    session.run.side_effect = [
        RuntimeError("synthetic inference error"),
        [np.array([[.01, .20, .79]], dtype=np.float32)],
    ]
    scores, errors = worker._score_frames(session, [frame] * 3, time.monotonic() + 2)
    assert scores == pytest.approx([.20, .20])
    assert errors == 1
    assert session.run.call_count == 2
