"""One record per table row or individual compact inventory item in ADR 001."""

from pathlib import Path
import json
import hashlib
import re
import sys
from collections import Counter

root = Path(__file__).resolve().parents[1]


def load(name):
    return json.loads((root / name).read_text())


source = (root / "ARCHITECTURE_V3.md").read_text()
contracts = load("milestone1/contracts.json")
policies = load("milestone4/policies.json")
adapters = load("milestone7/worker.json")[0]["result"]["adapters"]
route_file = "parity/authorization-continuous.json"
routes = {(m, p): roles for m, p, _, roles in load(route_file)}
previous = {(m, p): roles for m, p, _, roles in load("parity/authorization.json")}
implemented_command_parts = {
    "cancel_active_encode_cmd",
    "dashboard_cmd",
    "digest_cmd",
    "disk_cmd",
    "getlogs",
    "getminfo",
    "health_cmd",
    "history_cmd",
    "preset_cmd",
    "probe_cmd",
    "promote_queue",
    "qfilter_cmd",
    "qplan_cmd",
    "quiet_cmd",
    "settings_cmd",
    "tracks_cmd",
    "trim_cmd",
    "version2",
    "web_cmd",
    "webhook_cmd",
    "wrapped_cmd",
    "addqueue",
    "clearqueue",
    "failed_cmd",
    "help_",
    "listqueue",
    "listqueuep",
    "move_queue",
    "pause",
    "pauseafter",
    "qbulk_cmd",
    "qundo_cmd",
    "sort_queue",
    "start",
    "status",
    "temp_auth",
    "temp_unauth",
    "up",
}
implemented_command_parts.update(
    """
getthumb del_thumb restart nuke update2 clean allowgroupenc discap filter_ vfilter rmfilter
set_mux_args get_mux_args check change reffmpeg rss_handler enleech enleech2 en_list enselect
ladder_cmd en_download en_upload en_rename en_mux sample_cmd crftest_cmd split_cmd diff_cmd
norm_cmd hardsub_cmd compare_cmd abtest_cmd window_cmd sheet_cmd spoiler_cmd watermark_cmd
testcmd_cmd autorule_cmd capfmt_cmd cleanname_cmd fc_forward en_airing en_anime custom_rename
auto_rename v_auto_rename del_auto_rename qexport_cmd qimport_cmd edit_batch
""".split()
)
implemented_callback_parts = {
    "approval",
    "beck_callback",
    "disk_tools_callback",
    "health_panel_callback",
    "icommands_callback",
    "ihelp_callback",
    "queue_manage_callback",
    "settings_panel_callback",
    "turn_page_callback",
    "epause_callback",
    "eresume_callback",
    "noop_callback",
}
implemented_callback_parts.update(
    """
v_info back dl_stat upload_button_callback stats pres skip_jobs skip preview_actions_callback
crftest_apply_callback crftest_dismiss_callback tracks_picker_callback failed_jobs_callback
preset_tools_callback stall_watchdog_callback confirm_yes_callback confirm_no_callback
flex_tools_callback history_stats_callback autorule_proposal_callback queue_view_callback
qfilter_actions_callback dup_force_enqueue_callback yt_collection_callback fallback_callback_handler
""".split()
)
implemented_callback_parts.update(
    {
        "download_button_callback",
        "cancel_turn_callback",
        "estimator_callback",
        "retry_job_callback",
        "overflow_callback_router",
    }
)
# Delegate expressions pass their payload through the same bounded panel codec.
delegates = {"cb_data", "safe_cb", "value", "cb", "data", "self.callback_data"}
panel_actions = (
    "pre_ins_",
    "pre_del_",
    "trk_x_",
    "trk_p_",
    "trk_m_",
    "trk_s_",
    "trk_q_",
    "stl_w_",
    "rjob_c_",
    "rjob_m_",
    "rjob_p_",
    "crfe_",
    "flex_ab_",
)
settings_contract = load("milestone3/settings.json")["values"]

verified_routes = {
    ("POST", "/api/queue/upload_aux"): "parity/continuous_http.py",
    ("POST", "/api/queue/bulk"): "parity/continuous_http.py",
    ("POST", "/api/ops/cleanup"): "parity/continuous_http.py",
    ("POST", "/api/ops/tracemalloc"): "parity/continuous_http.py",
    ("POST", "/api/queue/configure"): "parity/continuous_http.py",
    ("POST", "/api/settings"): "parity/continuous_http.py",
    ("POST", "/api/queue/drain"): "parity/dashboard-writes.py",
    ("POST", "/api/queue/dedup"): "parity/dashboard-writes.py",
    ("POST", "/api/ops/host_health/reset"): "parity/gate.txt",
}
rows = []
counts = {}


def add(item, line, owner):
    label = item[0]
    state = "OPEN"
    evidence = None
    if title.startswith("Command"):
        assert item[3] == contracts["commands"][label][0]
        if item[3] in implemented_command_parts:
            state, evidence = "EFFECT_PARTIAL", "parity/CLOSING.md"
        else:
            state, evidence = "FILTER_ONLY", "milestone1/contracts.json"
    elif title.startswith("Callback"):
        assert owner.rsplit("::", 1)[1] == contracts["callbacks"][counts[title]][2]
        if owner.rsplit("::", 1)[1] in implemented_callback_parts:
            state, evidence = "EFFECT_PARTIAL", "parity/CLOSING.md"
        else:
            state, evidence = "FILTER_ONLY", "milestone1/contracts.json"
    elif title.startswith("Button"):
        template = item[1]
        partial = template in {
            "'hlth_ref'",
            "'dsk_ref'",
            "'ihelp'",
            "'icommands'",
            "'beck'",
            "'noop'",
            "'qm_open_1'",
            "'qm_back'",
            "f'web_{action}_{key}'",
            "'cfg_tog_quiet_pipeline'",
            "'cfg_tog_remux_pipeline'",
            "'cfg_tog_hwfb_pipeline'",
            "'cfg_tog_sheet_media'",
            "'cfg_tog_sample_media'",
            "'cfg_tog_bloat_guards'",
            "'cfg_tog_autocrop_perf'",
            "'cfg_tog_sthumb_media'",
        } or template.startswith(
            (
                "f'qpage_{",
                "f'qm_p_{",
                "f'qm_open_1_{",
                "'icmd_",
                "f'cfg_cycle_",
                "'cfg_profile_'",
            )
        )
        payload = template.removeprefix("f").strip("'").strip('"')
        partial = (
            partial
            or payload.startswith(
                (
                    "cfg_stp_",
                    "cfg_tog_",
                    "cfg_tab_",
                    "cfg_i_",
                    "preview ",
                    "hst_",
                    "cfmy_",
                    "cfmn_",
                    "qm_sel_",
                    "qm_top_",
                    "qm_pre_",
                    "qm_del_",
                    "qm_setp_",
                    "qf_top_",
                    "qf_del_",
                    "qv_",
                    "ytc_",
                    "dupf_",
                    "epause",
                    "eresume",
                    "skip",
                    "jskip",
                    "pres{",
                    "stl_s_",
                    "stl_r_",
                    "ar_apply_",
                    "ar_cancel_",
                    "trk_t_",
                    "flex_q_",
                    "crfa_",
                    "pre_use_",
                )
            )
            or payload
            in {
                "stats0",
                "stats1",
                "stats2",
                "status 🙆",
                "cfg_close",
                "qm_close",
                "fail_list",
                "fail_all",
                "fail_retry_trans",
                "fail_clr",
                "fail_x",
                "dsk_tmp",
                "dsk_x",
                "pre_x",
                "pre_ref",
                "crfd",
            }
        )
        if partial:
            state, evidence = "EFFECT_PARTIAL", "parity/CLOSING.md"
        elif template in delegates:
            state, evidence = "DELEGATE_PARTIAL", "v3/src/interactions.rs"
        elif (
            payload.startswith(panel_actions)
            or payload in {"dsk_dl", "fail_clr_perm"}
            or template == "make_callback_data('skip', _id)"
        ):
            state, evidence = "EFFECT_PARTIAL", "v3/src/interactions.rs"
    elif title.startswith("Runtime settings") and label in settings_contract:
        state, evidence = "SETTINGS_ROUNDTRIP", "parity/continuous_http.py"
    elif title.startswith("HTTP"):
        result = routes[label, item[1]]
        state, evidence = (
            ("UNIMPLEMENTED" if result.get("owner") == 501 else "ROUTE_ONLY"),
            route_file,
        )
        if (label, item[1]) in verified_routes:
            state, evidence = "OFFLINE_PATH_VERIFIED", verified_routes[label, item[1]]
        elif (
            previous[label, item[1]].get("owner") == 501 and result.get("owner") != 501
        ):
            state, evidence = "OFFLINE_PATH_PARTIAL", "parity/CONTINUATION.md"
    elif title.startswith("Browser"):
        assert (root / label).is_file()
        state, evidence = "ASSET_ONLY", "v3/src/assets.rs"
    elif title.startswith("Dashboard"):
        state, evidence = "PARTIAL", "milestone3/REPORT.md"
    elif title.startswith("Local extractor"):
        assert label in adapters
        state, evidence = "LOADED_ONLY", "milestone7/worker.json"
    elif title.startswith(("SQLite", "MongoDB")):
        state, evidence = "STORAGE_FIXTURE", "milestone2/REPORT.md"
    elif title.startswith("Registry"):
        assert policies[label]["tier"] == title.split()[-1], (
            label,
            policies[label]["tier"],
            title,
        )
        state, evidence = "POLICY_ONLY", "milestone4/policies.json"
    elif title.startswith("Upstream"):
        state = "INVENTORY_ONLY"
    rows.append(
        dict(
            section=title,
            line=line,
            fields=item,
            owner=owner,
            status=state,
            evidence=evidence,
        )
    )
    counts[title] += 1


expected = {}
first = source[: source.index("## 5. Feature parity matrix")].count("\n") + 1
for n, line in enumerate(source.splitlines(), 1):
    if n < first:
        continue
    if line.startswith("### "):
        title, total = re.fullmatch(r"### (.+) \((\d+)\)", line).groups()
        expected[title] = int(total)
        counts[title] = 0
        owner = None
    elif line.startswith("Owner "):
        owner = line.split("`")[1]
    elif line.startswith("| `"):
        fields = [
            x.strip().strip("`").replace(r"\|", "|")
            for x in line.strip("|").split(" | ")
        ]
        add(fields, n, fields[1] if title.startswith("Module") else fields[-1])
    elif line.startswith("`"):
        assert owner
        for item in re.findall(r"`([^`]+)`", line):
            add([item], n, owner)
assert expected == counts, [
    (s, expected[s], n) for s, n in counts.items() if n != expected[s]
]
assert len(routes) == 154 and len(policies) == 5849 and len(adapters) == 18
summary = Counter(row["status"] for row in rows)
artifact = dict(
    source_sha256=hashlib.sha256(source.encode()).hexdigest(),
    release="BLOCKED",
    wave9_registry_domains=5639,
    wave10_registry_domains=len(policies),
    extraction_source="e34041d9",
    alternate_http_smoke={
        "torrent_upload": "parity/continuous_http.py",
        "transient_retry": "parity/continuous_http.py",
    },
    gates={
        "telegram": "PENDING_LIVE_VERIFICATION",
        "fedora42": "ENV_BLOCKED",
        "24h_soak": "OPEN",
        "matched_cgroup": "OPEN",
        "functional_parity": "OPEN",
    },
    observed_owner_501={
        "at_31a55812": 5,
        "original_dashboard_probe": sum(
            roles.get("owner") == 501
            for _, _, _, roles in load("milestone3/authorization.json")
        ),
        "previous_dashboard_probe": sum(
            roles.get("owner") == 501 for roles in previous.values()
        ),
        "current_dashboard_probe": sum(
            roles.get("owner") == 501 for roles in routes.values()
        ),
        "separately_verified_with_durable_writer": [
            path
            for method, path in verified_routes
            if routes[method, path].get("owner") == 501
        ],
    },
    counts=counts,
    summary=summary,
    rows=rows,
)


def inventory():
    lines = [
        "# Handler and open obligation inventory",
        "",
        "Partial means that a path exists. A delegate has bounded payload handling. Neither label certifies V2 equivalence. See [qualification](CLOSING.md).",
        "",
    ]
    for section in counts:
        group = [r for r in rows if r["section"] == section]
        if not section.startswith(("Command", "Callback", "Button", "HTTP")):
            group = [r for r in group if r["status"] == "OPEN"]
        if not group:
            continue
        lines.extend([f"## {section}", ""])
        for status in sorted({r["status"] for r in group}):
            lines.extend([f"### {status}", ""])
            for r in group:
                if r["status"] != status:
                    continue
                fields = r["fields"]
                name = fields[0]
                if section.startswith("Command"):
                    name += f" → {r['owner']}"
                elif section.startswith("Callback"):
                    name = r["owner"]
                elif section.startswith("Button"):
                    name = f"{fields[1]} in {name}"
                elif section.startswith("HTTP"):
                    name += f" {fields[1]}"
                lines.append(f"- `{name}`")
            lines.append("")
    return "\n".join(lines)


index = root / "parity/OPEN_ITEMS.md"
if "--check" in sys.argv:
    assert index.read_text() == inventory(), "stale inventory"
else:
    index.write_text(inventory())
output = Path(__file__).with_name("coverage.json")
data = json.dumps(artifact, ensure_ascii=False, indent=1) + "\n"
if "--check" in sys.argv:
    assert output.read_text() == data, "stale coverage ledger"
else:
    output.write_text(data)
print(len(rows), summary)
