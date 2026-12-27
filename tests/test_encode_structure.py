"""Keep moved implementations and their historical imports identical."""
import ast
from pathlib import Path


def test_facade_contracts():
    from bot.workers.auto import (
        pipeline,
        pipeline_context,
        transcode_encode,
        transcode_encode_policy,
    )
    from bot.workers.handlers import queue, queue_enqueue, queue_enqueue_handlers

    assert pipeline.UploadJobContext is pipeline_context.UploadJobContext
    assert transcode_encode._finalize_media_policy is transcode_encode_policy._finalize_media_policy
    assert queue.pencode is queue_enqueue.pencode is queue_enqueue_handlers.pencode


def test_extracted_modules_do_not_import_their_facade():
    for folder, stem in [('handlers', 'queue_enqueue'), ('auto', 'transcode_encode'), ('auto', 'pipeline')]:
        for path in Path('bot/workers', folder).glob(stem + '_*.py'):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    assert (node.module or '').split('.')[-1] != stem
                    assert all(alias.name != stem for alias in node.names)
