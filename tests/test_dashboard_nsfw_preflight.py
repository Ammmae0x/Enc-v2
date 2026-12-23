"""Visual preflight status does not masquerade as active encoding."""

import shutil
import subprocess
from pathlib import Path

import pytest

from bot.utils import nsfw_visual
from bot.web import api


def test_preflight_status_does_not_fake_encode_progress(monkeypatch):
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [])
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(nsfw_visual, "_active_scan", ("balanced", 8))
    snapshot = api.overview()
    assert snapshot["preflight"] == {"kind": "nsfw_visual", "mode": "balanced", "samples": 8}
    assert snapshot["stages"]["encode"] is None
    assert snapshot["active_job"] is None
    monkeypatch.setattr(nsfw_visual, "_active_scan", None)
    assert api.overview()["preflight"] is None


def test_preflight_card_displays_before_encode():
    if not shutil.which("node"):
        pytest.skip("Node.js required for dashboard template")
    root = Path(__file__).resolve().parents[1]
    code = """
const fs=require('node:fs'),assert=require('node:assert/strict'),vm=require('node:vm');
const app=require('./tests/dashboard_source.cjs').readDashboardSource(process.argv[1]);
const el=(tag,cls,text)=>({tag,cls,text,children:[],append(...items){this.children.push(...items)},setAttribute(k,v){this[k]=v}});
const env=vm.createContext({el});
vm.runInContext(app.slice(app.indexOf('function updatePreflightIdle('),app.indexOf('function renderTodayOutput(')),env);
const card=env.renderPreflightStatus({kind:'nsfw_visual',mode:'thorough',samples:16});
assert.equal(card.role,'status');
assert.match(card.children[0].text,/NSFW visual scan/);
assert.match(card.children[1].text,/Before encoding.*16 frames/);
assert.equal(env.renderPreflightStatus(null),null);
const live={idleBadge:el('span'),idleTitle:el('h2'),idleText:el('p')};
env.updatePreflightIdle(live,{kind:'nsfw_visual',samples:8});
assert.equal(live.idleBadge.textContent,'Preflight');
assert.match(live.idleText.textContent,/8 frames before encoding/);
env.updatePreflightIdle(live,null);
assert.equal(live.idleBadge.textContent,'Idle');
"""
    subprocess.run(["node", "-e", code, str(root / "bot/web/app.js")], check=True, timeout=10)
