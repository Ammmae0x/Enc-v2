"""Delivery targets belong to a particular output, not just an encode pass."""

import pytest

from bot.utils import journal_utils as journal


@pytest.mark.parametrize("replacement", ["new-path", "same-path"])
def test_new_output_does_not_inherit_previous_delivery_receipts(tmp_path, replacement):
    store = str(tmp_path / "journal.json")
    source = tmp_path / "clip.mkv"
    output = tmp_path / "encoded.mkv"
    source.write_bytes(b"source fixture")
    output.write_bytes(b"first encode fixture")
    common = {"path": store, "dl_path": str(source), "template_hash": "a-preset"}

    journal.record_checkpoint("job", "ENCODED", out_path=str(output), **common)
    first = journal.record_checkpoint(
        "job", "UPLOADED_TG", out_path=str(output), uploaded_target="telegram", **common,
    )
    same_output = journal.record_checkpoint("job", "MUXED", out_path=str(output), **common)
    assert first["uploaded_targets"] == same_output["uploaded_targets"] == ["telegram"]

    if replacement == "new-path":
        output = tmp_path / "new-output.mkv"
    output.write_bytes(b"second encode fixture with more bytes")
    replaced = journal.record_checkpoint("job", "ENCODED", out_path=str(output), **common)

    assert not replaced.get("uploaded_targets")
    resumed = journal.load_valid_checkpoint("job", path=store)
    assert not resumed.get("uploaded_targets")
    assert resumed["out_path"] == str(output)
    delivered = journal.record_checkpoint(
        "job", "UPLOADED_TURBO", out_path=str(output), uploaded_target="turbo", **common,
    )
    assert delivered["uploaded_targets"] == ["turbo"]
