"""Positive classifications are job-scoped on both progress surfaces."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import shutil
import subprocess
from pathlib import Path

import pytest
from pyrogram.enums import ParseMode
from pyrogram.parser import Parser

from bot.web import api
from bot.workers.encoders.encode import Encoder
from bot.workers.auto import transcode


async def test_telegram_nsfw_label_only_for_positive_job():
    classified = Encoder("chat123:msg456", duration=100)
    classified.content_category = "nsfw"
    parser = Parser(None)
    for final in (False, True):
        for card in classified._format_progress_messages(is_final=final):
            parsed = await parser.parse(card, ParseMode.HTML)
            assert "🔞 Category: NSFW" in parsed["message"]
    assert classified.get_progress_summary().startswith("🔞 NSFW")
    for category in (None, "anime", "other"):
        other = Encoder("chat123:msg457", duration=100)
        other.content_category = category
        assert all("NSFW" not in card for card in other._format_progress_messages())
        assert "NSFW" not in other.get_progress_summary()


async def test_nsfw_label_is_present_before_start_and_on_oom_retry():
    calls = []

    def make_encoder(*args, **kwargs):
        enc = MagicMock()
        enc.is_cancelled = False
        enc.process = MagicMock(returncode=-9 if not calls else 0)
        enc.get_stderr_text = MagicMock(return_value="Killed" if not calls else "")

        async def start(cmd):
            assert enc.content_category == "nsfw"
            calls.append(cmd)

        enc.start = AsyncMock(side_effect=start)
        enc.callback = AsyncMock()
        enc.await_completion = AsyncMock(return_value=(b"", b""))
        return enc

    with (
        patch.object(transcode, "encoder", side_effect=make_encoder),
        patch.object(transcode, "s_remove"),
        patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock(return_value=None)),
    ):
        await transcode.execute_encode_with_fallback(
            cmd=["ffmpeg", "-i", "src.mkv", "-c:v", "libx265", "dst.mkv"],
            dl="src.mkv", out="dst.mkv", enc_id="1:1", sender=MagicMock(),
            sender_id=100, msg_t=MagicMock(), op=MagicMock(),
            input_duration=60, stime=0, content_category="nsfw",
        )
    assert len(calls) == 2


def test_overview_label_comes_from_current_job_not_previous_job(monkeypatch):
    monkeypatch.setattr(api.job_control, "active", None)
    enc = Encoder("chat123:msg456", duration=100)
    enc.content_category = "nsfw"
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    snapshot = api.overview()
    assert snapshot["active_job"]["category"] == "nsfw"
    assert snapshot["stages"]["encode"]["category"] == "nsfw"
    assert snapshot["active_category"] == "nsfw"
    enc.content_category = None
    assert api.overview()["active_category"] is None
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [])
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="encode", job=SimpleNamespace(decisions={"category": "nsfw"})))
    snapshot = api.overview()
    assert snapshot["active_category"] == "nsfw"
    assert snapshot["active_job"] is None
    monkeypatch.setattr(api.job_control, "active", None)
    assert api.overview()["active_category"] is None


def test_dashboard_positive_badge_is_not_scan_status():
    if not shutil.which("node"):
        pytest.skip("Node.js required for dashboard template")
    root = Path(__file__).resolve().parents[1]
    code = """
const fs=require('node:fs'), assert=require('node:assert/strict'), vm=require('node:vm');
const app=require('./tests/dashboard_source.cjs').readDashboardSource(process.argv[1]);
const el=(tag,cls,text)=>({tag,cls,text,children:[],append(...items){this.children.push(...items)},setAttribute(k,v){this[k]=v}});
const c=vm.createContext({el,svgBar:()=>el('svg'),fmtDur:()=> '00:01',fmtNum:()=> '1%',titleCase:s=>s,btn:()=>el('button'),paintConfirmedProgress(){},stopProgressMotion(){},progressIdentity(){return null;}});
vm.runInContext(app.slice(app.indexOf('function nsfwScanLabel('),app.indexOf('function liveCard(')),c);
vm.runInContext(app.slice(app.indexOf('function renderPipelineStage('),app.indexOf('function queueViewport(')),c);
vm.runInContext(app.slice(app.indexOf('function liveCard('),app.indexOf('function renderOverview(')),c);
vm.runInContext(app.slice(app.indexOf('function updatePreflightIdle('),app.indexOf('function renderTodayOutput(')),c);
const hasBadge=x=>x?.text==='🔞 NSFW' || x?.children?.some(hasBadge);
assert(hasBadge(c.renderPipelineStage('encode','02','Encode',{category:'nsfw',progress:20})));
assert(!hasBadge(c.renderPipelineStage('encode','02','Encode',{category:'other',progress:20})));
assert(hasBadge(c.liveCard({category:'nsfw',stage:'encode',progress_pct:20})));
assert(!hasBadge(c.liveCard({stage:'encode'})));
assert(!hasBadge(c.renderPipelineStage('encode','02','Encode',{category:'other',progress:20,nsfw_scan:{status:'no_flag',samples:8}})));
assert(!hasBadge(c.liveCard({stage:'encode',nsfw_scan:{status:'unavailable',reason:'runtime'}})));
const live={idleBadge:el('span'),idleTitle:el('h2'),idleText:el('p')};
c.updatePreflightIdle(live,{kind:'nsfw_visual',samples:8});
assert.equal(live.idleBadge.textContent,'Preflight');
c.updatePreflightIdle(live,null,'nsfw');
assert.equal(live.idleBadge.textContent,'🔞 NSFW');
c.updatePreflightIdle(live,null,null);
assert.equal(live.idleBadge.textContent,'Idle');
"""
    subprocess.run(["node", "-e", code, str(root / "bot/web/app.js")], check=True, timeout=10)
