"""Existing local image mirror caps must hold when an ordinary writer replaces a file."""
import base64
import json
import os
import tracemalloc

import pytest

from bot.utils import db_utils, watermark_utils


@pytest.mark.parametrize('kind', ['thumb', 'watermark'])
@pytest.mark.parametrize('final_size', [512 * 1024, 512 * 1024 + 1, 24 * 1024 * 1024])
def test_local_image_mirror_respects_cap_after_replace(monkeypatch, tmp_path, kind, final_size):
    monkeypatch.chdir(tmp_path)
    image = tmp_path / 'fonts' / 'synthetic-image.bin'
    image.parent.mkdir()
    header = b'\x89PNG\r\n\x1a\n' if kind == 'watermark' else b''
    replacement = tmp_path / 'replacement.bin'
    image.write_bytes(b'initial')
    with replacement.open('wb') as stream:
        stream.write(header)
        stream.truncate(final_size)
    replacement_done = False
    real_getsize = os.path.getsize

    def getsize(path):
        nonlocal replacement_done
        result = real_getsize(path)
        if not replacement_done and os.fspath(path) == str(image):
            os.replace(replacement, image)
            replacement_done = True
        return result

    monkeypatch.setattr(os.path, 'getsize', getsize)
    mirrors = []
    monkeypatch.setattr(db_utils, 'schedule_mongo_mirror', lambda payload, store: mirrors.append((payload, store)))
    cleared = []
    monkeypatch.setattr(db_utils, 'clear_local_thumb_deleted', lambda: cleared.append(True))
    limit = 512 * 1024
    config_path = tmp_path / 'watermark.json'
    cfg = {'enabled': True, 'mode': 'image', 'image_path': str(image), 'image_b64': 'stale'}
    tracemalloc.start()
    try:
        if kind == 'thumb':
            result = db_utils.save_thumb_store(str(image))
        else:
            result = watermark_utils.save_watermark_config(cfg, path=str(config_path))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert replacement_done
    assert image.stat().st_size == final_size
    if kind == 'thumb':
        assert cleared == [True]
        assert result is (final_size <= limit)
        assert len(mirrors) == int(result)
        if result:
            payload, store = mirrors[0]
            assert store == 'thumb'
            assert base64.b64decode(payload['image_b64']) == b'\x00' * final_size
    else:
        assert not mirrors  # Local isolated config path, no persistence service.
        assert json.loads(config_path.read_text()) == result
        if final_size <= limit:
            assert base64.b64decode(result['image_b64']) == header + b'\x00' * (final_size - len(header))
        else:
            assert 'image_b64' not in result
        assert result['enabled'] is True
        assert result['image_path'] == str(image)
    if final_size > limit:
        assert peak < 2 * 1024 * 1024


def test_watermark_preexisting_oversize_and_empty_behavior(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    image = tmp_path / 'fonts' / 'local-logo.png'
    image.parent.mkdir()
    cfg = {'mode':'image', 'image_path':str(image), 'image_b64':'old'}
    target = str(tmp_path / 'watermark.json')
    image.write_bytes(b'')
    assert 'image_b64' not in watermark_utils.save_watermark_config(cfg, path=target)
    with image.open('wb') as stream:
        stream.truncate(512 * 1024 + 1)
    assert 'image_b64' not in watermark_utils.save_watermark_config(cfg, path=target)
    image.unlink()
    assert watermark_utils.save_watermark_config(cfg, path=target)['image_b64'] == 'old'
