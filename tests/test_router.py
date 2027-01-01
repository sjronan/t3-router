"""Unit tests for t3-router core scoring, reservations, credit alerts, and MCP framing."""
from __future__ import annotations

import copy
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import mcp_server  # noqa: E402
import router_core as rc  # noqa: E402

NOW = dt.datetime(2026, 12, 13, 18, 42, 0, tzinfo=dt.timezone.utc)


def _sample_payloads() -> dict[str, dict]:
    """Mirrors the real 2026-12-13 10:42 AM PT quota snapshot."""
    return {
        "codex": {
            "checkedAt": "2026-12-13T18:41:00Z",
            "usageLimits": {
                "checkedAt": "2026-12-13T18:41:00Z",
                "windows": [
                    {
                        "id": "primary",
                        "kind": "weekly",
                        "label": "Weekly",
                        "usedPercent": 97,
                        "windowDurationMins": 10080,
                        "resetsAt": "2026-12-19T22:21:22Z",
                    }
                ],
                "resetCredits": {"availableCount": 1, "nextExpiresAt": "2026-12-26T05:55:44Z"},
            },
        },
        "claudeAgent": {
            "checkedAt": "2026-12-13T18:40:00Z",
            "usageLimits": {
                "checkedAt": "2026-12-13T18:40:00Z",
                "windows": [
                    {
                        "id": "seven_day",
                        "kind": "weekly",
                        "label": "Weekly",
                        "usedPercent": 34,
                        "windowDurationMins": 10080,
                        "resetsAt": "2026-12-16T04:00:00Z",
                    },
                    {
                        "id": "seven_day_fable",
                        "kind": "weekly",
                        "label": "Weekly Fable",
                        "usedPercent": 6,
                        "windowDurationMins": 10080,
                        "resetsAt": "2026-12-16T04:00:00Z",
                    },
                ],
            },
        },
        "claude-second": {
            "checkedAt": "2026-12-13T18:40:00Z",
            "usageLimits": {
                "checkedAt": "2026-12-13T18:40:00Z",
                "windows": [
                    {
                        "id": "seven_day",
                        "kind": "weekly",
                        "label": "Weekly",
                        "usedPercent": 4,
                        "windowDurationMins": 10080,
                        "resetsAt": "2026-12-18T11:00:00Z",
                    },
                    {
                        "id": "seven_day_fable",
                        "kind": "weekly",
                        "label": "Weekly Fable",
                        "usedPercent": 4,
                        "windowDurationMins": 10080,
                        "resetsAt": "2026-12-18T11:00:00Z",
                    },
                ],
                "resetCredits": {
                    "availableCount": 1,
                    "options": [
                        {
                            "creditId": "free_reset_oct_2026",
                            "label": "Weekly reset",
                            "availableCount": 1,
                            "expiresAt": "2026-12-16T04:59:00Z",
                        }
                    ],
                },
            },
        },
        "muse": {
            "version": 1,
            "accounts": [
                {
                    "id": "muse",
                    "label": "Muse Code Max Usage",
                    "providerInstanceId": "muse",
                    "windows": [
                    {
                        "id": "session",
                        "kind": "session",
                        "label": "Session",
                        "usedPercent": 9,
                        "windowDurationMins": 300,
                        "resetsAt": "2026-12-13T20:17:02Z",
                    },
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "label": "Weekly",
                        "usedPercent": 27,
                        "windowDurationMins": 10080,
                        "resetsAt": "2026-12-14T00:00:00Z",
                    },
                    ],
                }
            ],
        },
        "cursor": {
            "checkedAt": "2026-12-13T18:28:00Z",
            "usageLimits": {
                "checkedAt": "2026-12-13T18:28:00Z",
                "windows": [
                    {
                        "id": "totalPercentUsed",
                        "kind": "monthly",
                        "label": "Overall",
                        "usedPercent": 2,
                        "windowDurationMins": 44640,
                        "resetsAt": "2027-01-07T18:42:00Z",
                    },
                    {
                        "id": "apiPercentUsed",
                        "kind": "monthly",
                        "label": "Other Models",
                        "usedPercent": 2,
                        "windowDurationMins": 44640,
                        "resetsAt": "2027-01-07T18:42:00Z",
                    },
                ],
            },
        },
        "antigravity": {
            "version": 1,
            "accounts": [
                {
                    "id": "antigravity",
                    "windows": [
                        {
                            "id": "gemini-5h",
                            "kind": "session",
                            "label": "Gemini 5-hour",
                            "usedPercent": 7.25,
                            "resetsAt": "2026-12-13T19:40:19Z",
                        },
                        {
                            "id": "gemini-weekly",
                            "kind": "weekly",
                            "label": "Gemini Weekly",
                            "usedPercent": 5.41,
                            "resetsAt": "2026-12-19T21:53:15Z",
                        },
                        {"id": "3p-5h", "kind": "session", "label": "3P 5-hour", "usedPercent": 0.0},
                        {"id": "3p-weekly", "kind": "weekly", "label": "3P Weekly", "usedPercent": 0.0},
                    ],
                }
            ],
        },
    }


def _cfg(tmp_path: Path) -> dict:
    cfg = rc.load_config()
    cfg["settings"]["ledger_path"] = str(tmp_path / "ledger.jsonl")
    return cfg


def test_codex_critical_blocked_and_muse_upshifts_t2_t3(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=_sample_payloads(), ledger_entries=[])

    assert snap.buckets[("codex", "primary")].state == "CRITICAL"
    assert snap.buckets[("muse", "weekly")].state == "EXPIRING"
    assert snap.buckets[("claudeAgent", "seven_day")].state == "SURPLUS"
    assert snap.buckets[("claude-second", "seven_day")].state == "SURPLUS"

    # T2 build from Codex orchestrator must upshift onto expiring Muse Wonder Full 1.0 at medium effort.
    res = rc.pick_routes(cfg, snap, task_tier="T2", kind="build", orchestrator="codex", dry_run=True)
    pick = res["picks"][0]
    assert pick["providerInstanceId"] == "muse"
    assert pick["model"] == "muse-wonder-full-1.0"
    assert pick["upshifted"] is True
    assert pick["options"] == [{"id": "reasoningEffort", "value": "medium"}]

    # Codex must not appear in alternatives either.
    assert all(a["providerInstanceId"] != "codex" for a in pick["alternatives"])


def test_quality_floor_never_downgrades_t1(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Make Grok Build (cursor) expiring too — cursor only has T2/T3 models, so T1 must NEVER pick cursor.
    for w in payloads["cursor"]["usageLimits"]["windows"]:
        w["resetsAt"] = "2026-12-13T21:00:00Z"
    payloads["muse"]["accounts"][0]["windows"][1]["usedPercent"] = 95
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    res = rc.pick_routes(cfg, snap, task_tier="T1", kind="build", orchestrator="codex", dry_run=True)
    pick = res["picks"][0]
    assert pick["laneTier"] == "T1"
    assert pick["providerInstanceId"] != "cursor"


def test_cross_lab_review_blocks_antigravity_3p_for_anthropic_author(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Block Muse and Codex so Antigravity 3P Opus is very attractive, but author is anthropic.
    payloads["muse"]["accounts"][0]["windows"][1]["usedPercent"] = 95
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    res = rc.pick_routes(cfg, snap, task_tier="T1", kind="review", orchestrator="claudeAgent", exclude_lab="anthropic", dry_run=True)
    pick = res["picks"][0]
    assert pick["lab"] != "anthropic"
    assert pick["model"] == "gemini-4-neon"


def test_credit_alerts_kept_outside_score_with_rebate_guidance(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=_sample_payloads(), ledger_entries=[])
    report = rc.build_status_report(cfg, snap)
    by_prov = {a["provider"]: a for a in report["creditAlerts"]}

    assert by_prov["codex"]["recommendation"] == "REDEEM_WORTHWHILE"
    assert by_prov["codex"]["currentRebatePct"] == 97.0
    assert by_prov["claude-second"]["recommendation"] == "LOW_VALUE_LET_LAPSE"
    assert by_prov["claude-second"]["currentRebatePct"] == 4.0


def test_stale_cache_disables_upshift(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Staleness only exists on the t3_cache path; serve Muse's fixture windows
    # as a cache payload checked 3 hours ago (>120m TTL).
    cfg["providers"]["muse"] = {**cfg["providers"]["muse"], "source": "t3_cache"}
    windows = payloads["muse"]["accounts"][0]["windows"]
    payloads["muse"] = {
        "checkedAt": "2026-12-13T15:30:00Z",
        "usageLimits": {"checkedAt": "2026-12-13T15:30:00Z", "windows": windows},
    }
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    assert snap.buckets[("muse", "weekly")].stale is True
    assert snap.buckets[("muse", "weekly")].state == "ON-PACE"

    res = rc.pick_routes(cfg, snap, task_tier="T2", kind="build", orchestrator="codex", dry_run=True)
    # Must NOT pick stale Muse when fresh SURPLUS Claude / Antigravity / Grok exist.
    assert res["picks"][0]["providerInstanceId"] != "muse"


def test_batch_spreading_and_ledger_reservations(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Remove Muse expiring spike so SURPLUS lanes compete cleanly and spread across providers.
    payloads["muse"]["accounts"][0]["windows"][1]["resetsAt"] = "2026-12-19T22:00:00Z"
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    res = rc.pick_routes(cfg, snap, task_tier="T2", kind="build", orchestrator="codex", count=6, dry_run=False)
    provs = [p["providerInstanceId"] for p in res["picks"]]
    assert len(set(provs)) >= 3, f"Expected batch to fan out across >=3 providers, got {provs}"

    # Verify reservations were persisted and release works via outcome.
    entries = rc.read_ledger_entries(Path(cfg["settings"]["ledger_path"]), now=NOW)
    assert len(entries) == 6
    first_id = res["picks"][0]["routeId"]
    rc.record_outcome(cfg, first_id, "ok", lane_id=res["picks"][0]["laneId"], now=NOW)
    entries2 = rc.read_ledger_entries(Path(cfg["settings"]["ledger_path"]), now=NOW)
    _, active_after, _, _ = rc.compute_active_reservations(entries2, NOW, 15.0)
    assert sum(active_after.values()) == 5


def test_circuit_breaker_blocks_flaky_lane(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    entries = [
        {"event": "outcome", "ts": "2026-12-13T18:35:00Z", "routeId": "r1", "laneId": "muse:muse-wonder-full-1.0", "status": "error"},
        {"event": "outcome", "ts": "2026-12-13T18:38:00Z", "routeId": "r2", "laneId": "muse:muse-wonder-full-1.0", "status": "timeout"},
    ]
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=entries)
    res = rc.pick_routes(cfg, snap, task_tier="T1", kind="build", orchestrator="codex", dry_run=True)
    assert res["picks"][0]["laneId"] != "muse:muse-wonder-full-1.0"


def test_mcp_stdio_roundtrip() -> None:
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "quota_status", "arguments": {"compact": True}}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "quota_route", "arguments": {"tier": "T2", "orchestrator": "codex", "dry_run": True}},
        },
    ]
    payload = "\n".join(json.dumps(r) for r in reqs) + "\n"
    proc = subprocess.run(
        [sys.executable, str(REPO / "mcp_server.py")],
        input=payload,
        text=True,
        capture_output=True,
        timeout=10,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert [m["id"] for m in lines] == [1, 2, 3, 4]
    tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
    assert tool_names == ["quota_status", "quota_route", "quota_report_outcome"]
    assert not lines[2]["result"].get("isError")
    assert not lines[3]["result"].get("isError")
    assert len(lines[3]["result"]["structuredContent"]["picks"]) == 1


def test_failure_escalation_and_exclude_lane(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Remove Muse expiry spike so normal T3 -> T2 escalation is clear.
    payloads["muse"]["accounts"][0]["windows"][1]["resetsAt"] = "2026-12-19T22:00:00Z"
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    r1 = rc.pick_routes(cfg, snap, task_tier="T3", kind="mechanical", orchestrator="codex", dry_run=True)
    first_lane = r1["picks"][0]["laneId"]

    r2 = rc.pick_routes(
        cfg,
        snap,
        task_tier="T3",
        kind="mechanical",
        orchestrator="codex",
        attempt=2,
        exclude_lane=first_lane,
        dry_run=True,
    )
    p2 = r2["picks"][0]
    assert p2["escalated"] is True
    assert p2["taskTier"] == "T2"
    assert p2["laneId"] != first_lane
    assert rc.TIER_RANK[p2["laneTier"]] <= rc.TIER_RANK["T2"]


def test_unstarted_5h_anchor_preserved_for_single_t3(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Keep only Antigravity (Gemini already open 5h + 3P unstarted 5h) vs Grok (no 5h anchor).
    payloads["codex"]["usageLimits"]["windows"][0]["usedPercent"] = 97
    payloads["claudeAgent"]["usageLimits"]["windows"][0]["usedPercent"] = 95
    payloads["claude-second"]["usageLimits"]["windows"][0]["usedPercent"] = 95
    payloads["muse"]["accounts"][0]["windows"][1]["usedPercent"] = 95
    # Give cursor (Grok Build) ~+18pp slack (6 days elapsed of 31d = 19.4%, 2% used -> +17.4pp; set 1% used -> +18.4pp) to tie Antigravity 3P (+18pp).
    for w in payloads["cursor"]["usageLimits"]["windows"]:
        w["usedPercent"] = 1
        w["resetsAt"] = "2027-01-07T18:42:00Z"
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    res = rc.pick_routes(cfg, snap, task_tier="T3", kind="mechanical", orchestrator="codex", count=1, dry_run=True)
    # Must prefer cursor T3 (no unstarted 5h anchor) over tripping Antigravity 3P's unstarted 5h clock.
    assert res["picks"][0]["providerInstanceId"] == "cursor"


def test_affinity_key_cache_warmth_stickiness(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    payloads["muse"]["accounts"][0]["windows"][1]["resetsAt"] = "2026-12-19T22:00:00Z"
    # Prior pick 2 minutes ago on claude-second:claude-sonnet-5-6 with affinityKey="fc-pr42"
    prior_entries = [
        {
            "event": "pick",
            "ts": "2026-12-13T18:40:00Z",
            "routeId": "rt-prev-1",
            "affinityKey": "fc-pr42",
            "laneId": "claude-second:claude-sonnet-5-6",
            "providerInstanceId": "claude-second",
            "estimatedCostPct": 0.8,
            "buckets": [["claude-second", "seven_day"]],
            "dryRun": False,
        },
        {
            "event": "outcome",
            "ts": "2026-12-13T18:41:00Z",
            "routeId": "rt-prev-1",
            "laneId": "claude-second:claude-sonnet-5-6",
            "status": "ok",
        },
    ]
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=prior_entries)
    res = rc.pick_routes(
        cfg,
        snap,
        task_tier="T2",
        kind="build",
        orchestrator="codex",
        affinity_key="fc-pr42",
        dry_run=True,
    )
    assert res["picks"][0]["laneId"] == "claude-second:claude-sonnet-5-6"
    assert "cache_warm" in res["picks"][0]["reason"]

    # If the prior attempt errored, affinity must NOT keep sticking to the failed lane.
    err_entries = copy.deepcopy(prior_entries)
    err_entries[1]["status"] = "error"
    snap_err = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=err_entries)
    assert "fc-pr42" not in snap_err.warm_affinity_lanes


def test_past_reset_timestamp_clears_expiring_state(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # 2 minutes AFTER Muse's 2026-12-14T00:00:00Z reset, while cache still holds pre-reset 40% / resetsAt.
    after_reset = dt.datetime(2026, 12, 14, 0, 2, 0, tzinfo=dt.timezone.utc)
    for p in ("codex", "claudeAgent", "claude-second", "cursor"):
        payloads[p]["checkedAt"] = "2026-12-13T23:50:00Z"
        payloads[p]["usageLimits"]["checkedAt"] = "2026-12-13T23:50:00Z"
    # Past-reset staleness is a t3_cache behavior; serve Muse's windows that way.
    cfg["providers"]["muse"] = {**cfg["providers"]["muse"], "source": "t3_cache"}
    payloads["muse"] = {
        "checkedAt": "2026-12-13T23:50:00Z",
        "usageLimits": {
            "checkedAt": "2026-12-13T23:50:00Z",
            "windows": payloads["muse"]["accounts"][0]["windows"],
        },
    }
    snap = rc.load_quota_snapshot(cfg, now=after_reset, raw_provider_payloads=payloads, ledger_entries=[])

    mw = snap.buckets[("muse", "weekly")]
    assert mw.state == "ON-PACE"
    assert mw.stale is True

    res = rc.pick_routes(cfg, snap, task_tier="T2", kind="build", orchestrator="codex", dry_run=True)
    assert res["picks"][0]["providerInstanceId"] != "muse"


def test_doctor_treats_idle_cache_as_warn_not_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse
    import t3_route

    cfg = _cfg(tmp_path)
    # Create fake snapshot with one idle cache (6h old -> WARN) and one dead cache (50h old -> FAIL).
    snap = rc.QuotaSnapshot(
        captured_at=NOW,
        provider_ages_min={
            "codex": 2.0,
            "claudeAgent": 3.0,
            "claude-second": 4.0,
            "antigravity": 0.5,
            "muse": 360.0,   # 6h idle -> WARN
            "cursor": 10.0,
        },
        provider_errors={},
    )
    monkeypatch.setattr(rc, "load_config", lambda _p=None: cfg)
    monkeypatch.setattr(rc, "load_quota_snapshot", lambda _c: snap)

    code = t3_route.cmd_doctor(argparse.Namespace(config=None, json=True))
    out = json.loads(capsys.readouterr().out)
    muse_chk = next(c for c in out["checks"] if c["name"] == "quota:muse")
    assert muse_chk["status"] == "WARN"
    assert muse_chk["ok"] is True
    assert out["warned"] == 1
    assert out["failed"] == 0
    assert code == 0

    # Over 48h stale must still hard FAIL.
    snap.provider_ages_min["muse"] = 3000.0
    code2 = t3_route.cmd_doctor(argparse.Namespace(config=None, json=True))
    out2 = json.loads(capsys.readouterr().out)
    muse_chk2 = next(c for c in out2["checks"] if c["name"] == "quota:muse")
    assert muse_chk2["status"] == "FAIL"
    assert code2 == 1


def test_circuit_breaker_resolves_lane_id_from_pick_and_ignores_charter_rejected(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Outcomes omit laneId (real-world caller behavior); router must resolve laneId from matching pick.
    entries = [
        {"event": "pick", "ts": "2026-12-13T18:30:00Z", "routeId": "rt-a", "laneId": "muse:muse-wonder-full-1.0", "providerInstanceId": "muse", "buckets": [["muse", "weekly"]], "dryRun": False},
        {"event": "outcome", "ts": "2026-12-13T18:31:00Z", "routeId": "rt-a", "laneId": None, "status": "error"},
        {"event": "pick", "ts": "2026-12-13T18:34:00Z", "routeId": "rt-b", "laneId": "muse:muse-wonder-full-1.0", "providerInstanceId": "muse", "buckets": [["muse", "weekly"]], "dryRun": False},
        {"event": "outcome", "ts": "2026-12-13T18:35:00Z", "routeId": "rt-b", "laneId": None, "status": "error"},
        # Charter rejections on claudeAgent must NOT poison its rework rate.
        *[
            x
            for i in range(10)
            for x in (
                {"event": "pick", "ts": "2026-12-13T18:10:00Z", "routeId": f"rt-rej-{i}", "laneId": "claudeAgent:claude-opus-5-6", "providerInstanceId": "claudeAgent", "buckets": [["claudeAgent", "seven_day"]], "dryRun": False},
                {"event": "outcome", "ts": "2026-12-13T18:11:00Z", "routeId": f"rt-rej-{i}", "laneId": None, "status": "rejected", "notes": "charter override"},
            )
        ],
    ]
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=entries)
    assert snap.lane_health["muse:muse-wonder-full-1.0"]["errorsLast3In1h"] == 2
    assert "claudeAgent:claude-opus-5-6" not in snap.lane_health

    res = rc.pick_routes(cfg, snap, task_tier="T1", kind="build", orchestrator="codex", dry_run=True)
    assert res["picks"][0]["laneId"] != "muse:muse-wonder-full-1.0"

    # record_outcome also persists resolved laneId when caller omits it.
    rc.append_ledger_entry(Path(cfg["settings"]["ledger_path"]), entries[0])
    out_rec = rc.record_outcome(cfg, "rt-a", "ok", lane_id=None, now=NOW)
    assert out_rec["laneId"] == "muse:muse-wonder-full-1.0"


def test_exclude_providers_and_allow_providers_filters(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    payloads["muse"]["accounts"][0]["windows"][1]["resetsAt"] = "2026-12-19T22:00:00Z"
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    r_excl = rc.pick_routes(
        cfg,
        snap,
        task_tier="T2",
        kind="build",
        orchestrator="codex",
        exclude_providers=["claude-second", "claudeAgent"],
        count=3,
        dry_run=True,
    )
    assert all(p["providerInstanceId"] not in ("claude-second", "claudeAgent") for p in r_excl["picks"])

    r_allow = rc.pick_routes(
        cfg,
        snap,
        task_tier="T2",
        kind="build",
        orchestrator="codex",
        allow_providers=["cursor"],
        dry_run=False,
    )
    assert r_allow["picks"][0]["providerInstanceId"] == "cursor"
    logged = rc.read_ledger_entries(Path(cfg["settings"]["ledger_path"]), now=NOW)
    assert logged[-1]["allowProviders"] == ["cursor"]
    assert logged[-1]["excludeProviders"] is None


def test_two_stage_fallback_never_self_picks_scarce_when_other_provider_available(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Make EVERY provider SCARCE (not CRITICAL) — e.g. heavy launch sprint where all subs are ahead of pace.
    payloads["codex"]["usageLimits"]["windows"][0]["usedPercent"] = 55
    payloads["claudeAgent"]["usageLimits"]["windows"][0]["usedPercent"] = 80
    payloads["claude-second"]["usageLimits"]["windows"][0]["usedPercent"] = 60
    payloads["muse"]["accounts"][0]["windows"][1]["usedPercent"] = 55
    payloads["muse"]["accounts"][0]["windows"][1]["resetsAt"] = "2026-12-19T22:00:00Z"
    for w in payloads["cursor"]["usageLimits"]["windows"]:
        w["usedPercent"] = 50
    payloads["antigravity"]["accounts"][0]["windows"][1]["usedPercent"] = 65
    payloads["antigravity"]["accounts"][0]["windows"][3]["usedPercent"] = 50
    payloads["antigravity"]["accounts"][0]["windows"][3]["resetsAt"] = "2026-12-19T22:00:00Z"

    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])
    assert snap.buckets[("codex", "primary")].state == "SCARCE"

    # T2 from SCARCE codex must use Stage-1 fallback (SCARCE non-self provider), NEVER self-pick codex!
    res = rc.pick_routes(cfg, snap, task_tier="T2", kind="build", orchestrator="codex", dry_run=True)
    pick = res["picks"][0]
    assert pick["providerInstanceId"] != "codex"
    assert "fallback_scarce_other" in pick["reason"]


def test_orchestrator_pool_excludes_grok_and_muse_even_when_expiring(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    # In _sample_payloads(), Muse is EXPIRING (73% left in 5h) and Grok is SURPLUS,
    # yet master orchestrator pool must strictly be Opus / Neon / Astra only.
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=_sample_payloads(), ledger_entries=[])
    orch = rc.recommend_orchestrator(cfg, snap)
    assert orch
    allowed_provs = {"claudeAgent", "claude-second", "antigravity", "codex"}
    assert all(o["providerInstanceId"] in allowed_provs for o in orch)
    assert all(o["providerInstanceId"] not in ("muse", "cursor") for o in orch)


def test_provider_summary_state_uses_primary_weekly_bucket(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Antigravity 3P shared bucket is CRITICAL (97%), while primary Gemini Weekly is healthy (15%).
    payloads["antigravity"]["accounts"][0]["windows"][1]["usedPercent"] = 15
    payloads["antigravity"]["accounts"][0]["windows"][3]["usedPercent"] = 97
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])

    report = rc.build_status_report(cfg, snap)
    agy = next(p for p in report["providers"] if p["providerInstanceId"] == "antigravity")
    by_bid = {b["bucketId"]: b["state"] for b in agy["buckets"]}
    assert by_bid["3p-weekly"] == "CRITICAL"
    assert by_bid["gemini-weekly"] != "CRITICAL"
    assert agy["summaryState"] == by_bid["gemini-weekly"]


def test_credit_alert_waits_when_auto_reset_imminent(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # Codex is at 97% used, but resets naturally in 30 minutes (2026-12-13T19:12:00Z).
    payloads["codex"]["usageLimits"]["windows"][0]["resetsAt"] = "2026-12-13T19:12:00Z"
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])
    report = rc.build_status_report(cfg, snap)
    by_prov = {a["provider"]: a for a in report["creditAlerts"]}
    assert by_prov["codex"]["recommendation"] == "WAIT_FOR_AUTO_RESET"


def test_http_quota_unused_window_503_treated_as_fresh_zero_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error

    cfg = _cfg(tmp_path)
    payloads = _sample_payloads()
    # 1. Payload dict with server_sent_no_usage error.
    payloads["muse"] = {
        "error": "muse usage returned no allowance: server_sent_no_usage; this can happen before your first use in a new window"
    }
    snap = rc.load_quota_snapshot(cfg, now=NOW, raw_provider_payloads=payloads, ledger_entries=[])
    assert "muse" not in snap.provider_errors
    assert snap.buckets[("muse", "weekly")].used_pct == 0.0
    assert snap.buckets[("muse", "weekly")].state == "SURPLUS"
    assert snap.buckets[("muse", "session")].used_pct == 0.0
    assert snap.buckets[("muse", "session")].resets_at is None

    # 2. HTTP 503 HTTPError with server_sent_no_usage body (live :3775/quota behavior).
    cfg_muse_only = copy.deepcopy(cfg)
    cfg_muse_only["providers"] = {"muse": cfg["providers"]["muse"]}

    def _raise_503(url: str, timeout: float = 8.5) -> dict:
        body = b'{"error": "muse usage returned no allowance: server_sent_no_usage"}'
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(body))  # type: ignore[arg-type]

    monkeypatch.setattr(rc, "_fetch_http_json", _raise_503)
    snap2 = rc.load_quota_snapshot(cfg_muse_only, now=NOW, raw_provider_payloads=None, ledger_entries=[])
    assert "muse" not in snap2.provider_errors
    assert snap2.provider_ages_min["muse"] == 0.0
    assert snap2.buckets[("muse", "weekly")].state == "SURPLUS"

    # 3. Real 503 without server_sent_no_usage still surfaces as provider_error.
    def _raise_real_503(url: str, timeout: float = 8.5) -> dict:
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(b'{"error": "upstream down"}'))  # type: ignore[arg-type]

    monkeypatch.setattr(rc, "_fetch_http_json", _raise_real_503)
    snap3 = rc.load_quota_snapshot(cfg_muse_only, now=NOW, raw_provider_payloads=None, ledger_entries=[])
    assert "muse" in snap3.provider_errors



