"""Queue inspection must not borrow another job's similarly named source."""
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import media_profile
from bot.web import api


async def test_duplicate_pending_job_uses_its_own_metadata(monkeypatch, tmp_path):
    active_id, pending_id = (1, 2), (1, 3)
    name = "Episode.mkv"
    staged = tmp_path / name
    staged.write_bytes(b"synthetic active file")
    monkeypatch.setattr(_bot, "queue", {active_id: [name], pending_id: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {pending_id: {"width": 1920, "height": 1080}})
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="encode", job=SimpleNamespace(queue_id=active_id, _id="active-job"),
    ))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: (
        SimpleNamespace(enc_id="active-job", _input_file=str(staged)),
    ))
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(staged))
    inspection = AsyncMock(return_value={"video": {"resolution": "128x96"}})
    monkeypatch.setattr(media_profile, "build_media_inspection", inspection)

    data = await api.inspect_queue_job({"id": api.identity(pending_id)})

    assert data["probed"] is False
    assert data["inspection"]["video"]["resolution"] == "1920x1080"
    inspection.assert_not_awaited()


async def test_active_job_uses_owned_renamed_input_not_basename(monkeypatch, tmp_path):
    qid = (1, 2)
    name = "Episode.mkv"
    other = tmp_path / name
    owned = tmp_path / "unique-staging.mkv"
    other.write_bytes(b"synthetic other")
    owned.write_bytes(b"synthetic owner")
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="encode", job=SimpleNamespace(queue_id=qid, _id="active-job"),
    ))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: (
        SimpleNamespace(enc_id="other-job", _input_file=str(other)),
        SimpleNamespace(enc_id="active-job", _input_file=str(owned)),
    ))
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(other))
    inspection = AsyncMock(return_value={"video": {"resolution": "128x96"}})
    monkeypatch.setattr(media_profile, "build_media_inspection", inspection)

    data = await api.inspect_queue_job({"id": api.identity(qid)})

    assert data["probed"] is True
    inspection.assert_awaited_once_with(str(owned), filename=name)


async def test_pending_job_does_not_probe_an_unowned_active_basename(monkeypatch, tmp_path):
    qid = (1, 3)
    name = "Episode.mkv"
    staged = tmp_path / name
    staged.write_bytes(b"synthetic other file")
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {"height": 720}})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: (
        SimpleNamespace(enc_id="other-job", _input_file=str(staged)),
    ))
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(staged))
    inspection = AsyncMock()
    monkeypatch.setattr(media_profile, "build_media_inspection", inspection)
    data = await api.inspect_queue_job({"id": api.identity(qid)})
    assert data["probed"] is False
    inspection.assert_not_awaited()


async def test_name_collision_added_while_locating_file_uses_metadata(monkeypatch, tmp_path):
    qid = (1, 3)
    name = "Episode.mkv"
    staged = tmp_path / name
    staged.write_bytes(b"synthetic staged file")
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {"height": 720}})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())

    def find_path(*_args):
        _bot.queue[(1, 4)] = [name]
        return str(staged)

    monkeypatch.setattr(api.os_utils, "safe_join_under", find_path)
    inspection = AsyncMock()
    monkeypatch.setattr(media_profile, "build_media_inspection", inspection)
    data = await api.inspect_queue_job({"id": api.identity(qid)})
    assert data["probed"] is False
    inspection.assert_not_awaited()


async def test_same_named_queued_files_report_correct_actual_video_or_pending_metadata(monkeypatch, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    from bot.utils import media_sampling

    active_id, pending_id = (1, 2), (1, 3)
    name = "Episode.mkv"
    active_source = tmp_path / "active-staging.mkv"
    wrong_source = tmp_path / name
    for file, size in ((active_source, "128x96"), (wrong_source, "320x240")):
        await media_sampling.run(
            "-f", "lavfi", "-i", f"testsrc2=s={size}:r=10:d=2",
            "-c:v", "libx264", "-threads", 1, str(file),
        )

    monkeypatch.setattr(_bot, "queue", {active_id: [name], pending_id: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {pending_id: {"width": 1920, "height": 1080}})
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="encode", job=SimpleNamespace(queue_id=active_id, _id="active-job"),
    ))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: (
        SimpleNamespace(enc_id="active-job", _input_file=str(active_source)),
    ))
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(wrong_source))

    actual = await api.inspect_queue_job({"id": api.identity(active_id)})
    pending = await api.inspect_queue_job({"id": api.identity(pending_id)})
    assert actual["probed"] is True
    assert actual["inspection"]["video"]["resolution"] == "128x96"
    assert pending["probed"] is False
    assert pending["inspection"]["video"]["resolution"] == "1920x1080"


async def test_replaced_source_during_inspection_returns_queue_metadata(monkeypatch, tmp_path):
    qid = (1, 3)
    name = "Episode.mkv"
    staged = tmp_path / name
    staged.write_bytes(b"original source")
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {"width": 1920, "height": 1080}})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(staged))

    async def probe(*_args, **_kwargs):
        replacement = tmp_path / "replacement.mkv"
        replacement.write_bytes(b"different source")
        replacement.replace(staged)
        return {"video": {"resolution": "128x96"}}

    monkeypatch.setattr(media_profile, "build_media_inspection", probe)
    data = await api.inspect_queue_job({"id": api.identity(qid)})
    assert data["probed"] is False
    assert data["inspection"]["video"]["resolution"] == "1920x1080"


async def test_source_removed_during_inspection_returns_queue_metadata(monkeypatch, tmp_path):
    qid = (1, 3)
    name = "Episode.mkv"
    staged = tmp_path / name
    staged.write_bytes(b"original source")
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {"height": 720}})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(staged))

    async def probe(*_args, **_kwargs):
        staged.unlink()
        raise FileNotFoundError("source disappeared")

    monkeypatch.setattr(media_profile, "build_media_inspection", probe)
    data = await api.inspect_queue_job({"id": api.identity(qid)})
    assert not data["probed"]
    assert data["inspection"]["video"]["height"] == 720


async def test_stable_source_probe_error_remains_visible(monkeypatch, tmp_path):
    qid = (1, 3)
    name = "Episode.mkv"
    staged = tmp_path / name
    staged.write_bytes(b"stable source")
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.os_utils, "safe_join_under", lambda *_args: str(staged))
    monkeypatch.setattr(media_profile, "build_media_inspection", AsyncMock(side_effect=ValueError("invalid media")))
    with pytest.raises(ValueError, match="invalid media"):
        await api.inspect_queue_job({"id": api.identity(qid)})
