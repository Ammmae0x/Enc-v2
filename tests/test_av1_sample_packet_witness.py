"""Complete, bounded packet bytes are distinct from the short sample's file size."""
import json
from unittest.mock import AsyncMock

import pytest

from bot.utils import av1_adaptive_preview as preview
from bot.utils.av1_retention_clock import parse_sample_video_packet_bytes


@pytest.mark.parametrize("fps", [24, 25, 30, 60])
def test_packet_sum_supports_exact_sample_cardinality(fps):
    sizes = list(range(1, fps * 4 + 1))
    payload = json.dumps({"packets": [{"size": str(n)} for n in sizes]})
    assert parse_sample_video_packet_bytes(payload, expected_frames=fps * 4,
                                           file_bytes=sum(sizes) + 2) == sum(sizes)


@pytest.mark.parametrize("fault", [
    "missing", "short", "extra", "zero", "negative", "bool", "float", "overflow", "duplicate", "oversized",
])
def test_sample_packet_witness_fails_closed(fault):
    packets = [{"size": "2"} for _ in range(100)]
    if fault == "short":
        packets.pop()
    elif fault == "extra":
        packets.append({"size": "2"})
    elif fault == "missing":
        packets[0] = {}
    elif fault in ("zero", "negative", "bool", "float", "overflow"):
        packets[0]["size"] = {"zero": 0, "negative": -1, "bool": True,
                              "float": 1.5, "overflow": "999999999999999999"}[fault]
    payload = json.dumps({"packets": packets})
    if fault == "duplicate":
        payload = payload.replace('"size": "2"', '"size": "2", "size": "4"', 1)
    elif fault == "oversized":
        payload += " " * 131072
    with pytest.raises(ValueError):
        parse_sample_video_packet_bytes(payload, expected_frames=100, file_bytes=300)


@pytest.mark.parametrize("fps,cadence_rate", [(25, None), (30, (30000, 1001)), (60, None)])
@pytest.mark.asyncio
async def test_packet_probe_is_video_only_and_bounded(monkeypatch, fps, cadence_rate):
    runner = AsyncMock()
    probe = AsyncMock(return_value=(json.dumps({"packets": [{"size": "2"}] * (fps * 4)}), .05))
    monkeypatch.setattr(preview, "_run_bounded", probe)
    assert await preview._sample_video_packet_bytes("local.mkv", runner, fps, cadence_rate=cadence_rate,
                                                    file_bytes=1000) == 8 * fps
    argv, passed_runner = probe.await_args.args
    assert argv == ["ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
                    "-select_streams", "V:0", "-show_packets", "-show_entries", "packet=size",
                    "-of", "json", "-i", "local.mkv"]
    assert passed_runner is runner
    assert probe.await_args.kwargs == {"floor": 320, "timeout": 12.0, "max_stdout": 131072}


def test_actual_native25_packet_evidence_replays_exact_report():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "docs/research"
    witness = json.loads((root / "av1-native25-packet-witness.json").read_text())
    prior = json.loads((root / "av1-native25-gradient-payload.json").read_text())["fixtures"]["noise"]["trials"]
    assert witness["production_defaults_changed"] is witness["cgroup_1gb_validated"] is False
    totals = []
    for key, tag in (("reference", "ref"), ("candidate", "q43")):
        row = witness[key]
        payload = json.dumps({"packets": [{"size": str(s)} for s in row["packet_sizes"]]})
        assert row["file_bytes"] == prior[tag]["file_bytes"]
        total = parse_sample_video_packet_bytes(payload, expected_frames=100, file_bytes=row["file_bytes"])
        assert total == prior[tag]["packet_bytes"]
        totals.append(total)
    assert witness["candidate"]["file_bytes"] - witness["reference"]["file_bytes"] == -6
    assert totals == [6349, 8787]
