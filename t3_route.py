#!/usr/bin/env python3
"""CLI entrypoint for t3-route (symlinked to ~/bin/t3-route)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import router_core as rc  # noqa: E402


def cmd_status(args: argparse.Namespace) -> int:
    cfg = rc.load_config(Path(args.config) if args.config else None)
    snap = rc.load_quota_snapshot(cfg)
    report = rc.build_status_report(cfg, snap)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(rc.format_status_human(report, compact=args.compact))
    return 0


def cmd_pick(args: argparse.Namespace) -> int:
    cfg = rc.load_config(Path(args.config) if args.config else None)
    snap = rc.load_quota_snapshot(cfg)
    result = rc.pick_routes(
        cfg,
        snap,
        task_tier=args.tier,
        kind=args.kind,
        orchestrator=args.orchestrator,
        exclude_lab=args.exclude_lab,
        exclude_lane=args.exclude_lane,
        exclude_providers=args.exclude_provider,
        allow_providers=args.allow_provider,
        attempt=args.attempt,
        affinity_key=args.affinity_key,
        count=args.count,
        dry_run=args.dry_run,
        allow_critical=args.allow_critical,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if not result["picks"]:
            print("No eligible route found.", file=sys.stderr)
            return 2
        for i, p in enumerate(result["picks"], 1):
            opts = ", ".join(f"{o['id']}={o['value']}" for o in p.get("options", []))
            prefix = f"[{i}] " if len(result["picks"]) > 1 else ""
            print(
                f"{prefix}{p['providerInstanceId']} / {p['model']} ({opts}) "
                f"| state={p['state']} score={p['score']} | {p['reason']} | routeId={p['routeId']}"
            )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    cfg = rc.load_config(Path(args.config) if args.config else None)
    entry = rc.record_outcome(cfg, args.route_id, args.status, lane_id=args.lane_id, notes=args.notes)
    if args.json:
        print(json.dumps(entry, indent=2))
    else:
        print(f"Recorded outcome {entry['status']} for {entry['routeId']}")
    return 0


def cmd_provider_state(args: argparse.Namespace) -> int:
    """Fast single-provider state query for hooks (prints STATE usedPercent)."""
    cfg = rc.load_config(Path(args.config) if args.config else None)
    snap = rc.load_quota_snapshot(cfg)
    report = rc.build_status_report(cfg, snap)
    for p in report["providers"]:
        if p["providerInstanceId"] == args.provider:
            wb = [b for b in p["buckets"] if b["kind"] != "session"]
            used = wb[0]["usedPercent"] if wb else -1.0
            print(f"{p['summaryState']} {used:.1f}")
            return 0
    print("UNKNOWN -1.0")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = rc.load_config(Path(args.config) if args.config else None)
    snap = rc.load_quota_snapshot(cfg)
    home = Path.home()
    # status is one of "PASS", "WARN", "FAIL"
    checks: list[tuple[str, str, str]] = []

    # 1. Quota data freshness (idle cache > stale_after_minutes up to 48h -> WARN, not FAIL)
    stale_min = float(cfg.get("settings", {}).get("stale_after_minutes", 120.0))
    hard_stale_min = float(cfg.get("settings", {}).get("doctor_hard_stale_minutes", 2880.0))
    for pid in cfg.get("providers", {}):
        err = snap.provider_errors.get(pid)
        age = snap.provider_ages_min.get(pid)
        if err:
            checks.append((f"quota:{pid}", "FAIL", err))
        elif age is None:
            checks.append((f"quota:{pid}", "FAIL", "missing timestamp"))
        elif age > hard_stale_min:
            checks.append((f"quota:{pid}", "FAIL", f"stale ({age:.1f}m > {hard_stale_min:.0f}m)"))
        elif age > stale_min:
            checks.append((f"quota:{pid}", "WARN", f"idle cache ({age:.1f}m > {stale_min:.0f}m; treated as ON-PACE)"))
        else:
            checks.append((f"quota:{pid}", "PASS", f"fresh ({age:.1f}m ago)"))

    # 2. Harness MCP + instructions + skill checks
    def has_text(path: Path, needle: str) -> tuple[str, str]:
        if not path.exists():
            return "FAIL", f"missing {path}"
        txt = path.read_text(encoding="utf-8", errors="ignore")
        return ("PASS" if needle in txt else "FAIL", "ok" if needle in txt else f"missing '{needle}' in {path}")

    harness_files = [
        ("mcp:claude-c1", home / ".claude.json", '"t3_router"'),
        ("mcp:claude-c2", home / ".claude-second/.claude.json", '"t3_router"'),
        ("mcp:codex", home / ".codex/config.toml", "[mcp_servers.t3_router]"),
        ("mcp:grok", home / ".grok/config.toml", "[mcp_servers.t3_router]"),
        ("mcp:muse", home / ".config/muse/settings.json", '"t3_router"'),
        ("mcp:agy-home", home / ".gemini/config/mcp_config.json", '"t3_router"'),
        ("rules:claude", home / ".claude/CLAUDE.md", "<!-- t3-router:begin -->"),
        ("rules:codex", home / ".codex/AGENTS.md", "<!-- t3-router:begin -->"),
        ("rules:muse", home / ".config/muse/AGENTS.md", "<!-- t3-router:begin -->"),
        ("rules:agy-home", home / ".gemini/config/AGENTS.md", "<!-- t3-router:begin -->"),
        ("rules:grok", home / ".grok/rules/t3-router.md", "<!-- t3-router:begin -->"),
        ("skill:claude-c1", home / ".claude/skills/route-first/SKILL.md", "name: route-first"),
        ("skill:claude-c2", home / ".claude-second/skills/route-first/SKILL.md", "name: route-first"),
        ("skill:codex", home / ".codex/skills/route-first/SKILL.md", "name: route-first"),
        ("skill:muse", home / ".config/muse/skills/route-first/SKILL.md", "name: route-first"),
        ("skill:agy", home / ".gemini/config/skills/route-first/SKILL.md", "name: route-first"),
        ("wave:claude-c1", home / ".claude/skills/wave-rollover/SKILL.md", "name: wave-rollover"),
        ("wave:claude-c2", home / ".claude-second/skills/wave-rollover/SKILL.md", "name: wave-rollover"),
        ("wave:codex", home / ".codex/skills/wave-rollover/SKILL.md", "name: wave-rollover"),
        ("wave:muse", home / ".config/muse/skills/wave-rollover/SKILL.md", "name: wave-rollover"),
        ("wave:agy", home / ".gemini/config/skills/wave-rollover/SKILL.md", "name: wave-rollover"),
    ]
    for label, path, needle in harness_files:
        st, msg = has_text(path, needle)
        checks.append((label, st, msg))

    # T3 Antigravity per-hash dirs
    t3_agy_root = home / ".t3/userdata/providers/antigravity"
    if t3_agy_root.is_dir():
        for hdir in sorted(t3_agy_root.iterdir()):
            cdir = hdir / "config"
            if not cdir.is_dir():
                continue
            st1, msg1 = has_text(cdir / "mcp_config.json", '"t3_router"')
            st2, msg2 = has_text(cdir / "AGENTS.md", "<!-- t3-router:begin -->")
            checks.append((f"t3-agy-mcp:{hdir.name[:8]}", st1, msg1))
            checks.append((f"t3-agy-rules:{hdir.name[:8]}", st2, msg2))

    # Claude hooks
    for cname, spath in [
        ("hooks:claude-c1", home / ".claude/settings.json"),
        ("hooks:claude-c2", home / ".claude-second/settings.json"),
    ]:
        st, msg = has_text(spath, "t3-router-quota-banner.sh")
        checks.append((cname, st, msg))

    passed = sum(1 for _, st, _ in checks if st == "PASS")
    warned = sum(1 for _, st, _ in checks if st == "WARN")
    failed = sum(1 for _, st, _ in checks if st == "FAIL")
    if args.json:
        print(json.dumps({"passed": passed, "warned": warned, "failed": failed, "checks": [
            {"name": n, "status": st, "ok": st != "FAIL", "detail": d} for n, st, d in checks
        ]}, indent=2))
    else:
        warn_part = f", {warned} warned" if warned else ""
        print(f"t3-route doctor: {passed}/{len(checks)} passed{warn_part}, {failed} failed")
        for name, st, detail in checks:
            print(f"  [{st:4s}] {name:24s} {detail}")
    return 0 if failed == 0 else 1


def _heuristic_tier_from_child(model: str | None, title: str | None) -> tuple[str, str]:
    t = (title or "").lower()
    m = (model or "").lower()
    if any(k in t for k in ("review", "audit", "council", "sol-loop", "red-team")):
        return "T1", "review"
    if any(k in t for k in ("architecture", "migration", "security", "auth", "stripe", "rls", "design")):
        return "T1", "build"
    if any(k in t for k in ("extract", "batch", "sweep", "classify", "scrape", "inventory")):
        return "T4", "batch"
    if any(k in t for k in ("doc", "readme", "test", "lint", "typo", "copy", "summary", "check")):
        return "T3", "mechanical"
    if any(k in m for k in ("haiku", "luna", "spark", "hydrogen", "fast")):
        return "T3", "mechanical"
    return "T2", "build"


def cmd_replay(args: argparse.Namespace) -> int:
    """Counterfactual replay over recent statev2.sqlite child delegations."""
    cfg = rc.load_config(Path(args.config) if args.config else None)
    snap = rc.load_quota_snapshot(cfg)
    db_path = Path.home() / ".t3/userdata/statev2.sqlite"
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%S")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        """
        SELECT pt.provider_instance_id AS parent_prov,
               s.provider_instance_id AS actual_child_prov,
               json_extract(s.payload_json, '$.model') AS actual_model,
               ct.title AS child_title
        FROM orchestration_v2_projection_subagents s
        JOIN orchestration_v2_projection_threads pt ON pt.thread_id = s.thread_id
        LEFT JOIN orchestration_v2_projection_threads ct ON ct.thread_id = s.child_thread_id
        WHERE s.started_at >= ?
        ORDER BY s.started_at DESC
        LIMIT ?
        """,
        (cutoff, args.limit),
    ).fetchall()
    con.close()

    actual_counts: dict[str, int] = {}
    routed_counts: dict[str, int] = {}
    actual_self = 0
    routed_self = 0
    upshifted = 0

    for parent_prov, actual_prov, actual_model, child_title in rows:
        ap = str(actual_prov or "unknown")
        actual_counts[ap] = actual_counts.get(ap, 0) + 1
        if parent_prov and ap == parent_prov:
            actual_self += 1

        tier, kind = _heuristic_tier_from_child(actual_model, child_title)
        parent_lab = (cfg.get("providers", {}).get(parent_prov or "") or {}).get("lab")
        exclude_lab = parent_lab if kind == "review" else None
        res = rc.pick_routes(
            cfg,
            snap,
            task_tier=tier,
            kind=kind,
            orchestrator=parent_prov,
            exclude_lab=exclude_lab,
            count=1,
            dry_run=True,
            record_ledger=False,
        )
        if res["picks"]:
            rp = res["picks"][0]["providerInstanceId"]
            routed_counts[rp] = routed_counts.get(rp, 0) + 1
            if parent_prov and rp == parent_prov:
                routed_self += 1
            if res["picks"][0].get("upshifted"):
                upshifted += 1

    total = len(rows)
    out = {
        "days": args.days,
        "sampledChildren": total,
        "actualSelfDelegationPct": round(100.0 * actual_self / total, 1) if total else 0.0,
        "routedSelfDelegationPct": round(100.0 * routed_self / total, 1) if total else 0.0,
        "upshiftedCount": upshifted,
        "actualByProvider": dict(sorted(actual_counts.items(), key=lambda kv: -kv[1])),
        "routedByProvider": dict(sorted(routed_counts.items(), key=lambda kv: -kv[1])),
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Shadow replay over last {args.days}d ({total} children, using live quota snapshot):")
        print(
            f"  Self-delegation: {out['actualSelfDelegationPct']}% actual -> "
            f"{out['routedSelfDelegationPct']}% routed ({upshifted} upshifted to expiring/surplus lanes)"
        )
        print(f"  Actual mix: {out['actualByProvider']}")
        print(f"  Routed mix: {out['routedByProvider']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="t3-route", description="Quota-aware subscription router for T3 Code")
    p.add_argument("--config", help="Path to routing.json (default: repo routing.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("status", help="Show live quota board and recommended orchestrator")
    ps.add_argument("--json", action="store_true")
    ps.add_argument("--compact", action="store_true", help="Compact 2-3 line summary for hooks")
    ps.set_defaults(func=cmd_status)

    pp = sub.add_parser("pick", help="Select optimal subscription/model target for a delegated task")
    pp.add_argument("--tier", required=True, choices=["T1", "T2", "T3", "T4"])
    pp.add_argument("--kind", default="build", choices=["build", "review", "research", "mechanical", "batch"])
    pp.add_argument("--orchestrator", help="Active orchestrator providerInstanceId (for self-preservation)")
    pp.add_argument("--exclude-lab", help="Lab to exclude (e.g. anthropic/openai/google/meta/xai for cross-lab review)")
    pp.add_argument("--exclude-lane", action="append", help="Lane ID(s) to exclude (e.g. failed lane on retry)")
    pp.add_argument("--exclude-provider", action="append", help="Provider instance ID(s) to exclude (e.g. claude-second)")
    pp.add_argument("--allow-provider", action="append", help="Restrict selection to these provider instance ID(s)")
    pp.add_argument("--attempt", type=int, default=1, help="Retry attempt (>=2 escalates task tier by 1)")
    pp.add_argument("--affinity-key", help="Short-TTL prompt-cache stickiness key (e.g. repo-pr42)")
    pp.add_argument("--count", type=int, default=1, help="Number of parallel tasks to distribute")
    pp.add_argument("--dry-run", action="store_true", help="Do not write reservations to the ledger")
    pp.add_argument("--allow-critical", action="store_true", help="Allow routing into CRITICAL buckets")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=cmd_pick)

    pr = sub.add_parser("report", help="Record outcome (ok|error|rework|rejected) for a routeId")
    pr.add_argument("--route-id", required=True)
    pr.add_argument("--status", required=True, choices=["ok", "error", "failed", "timeout", "rework", "rejected"])
    pr.add_argument("--lane-id")
    pr.add_argument("--notes")
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(func=cmd_report)

    pg = sub.add_parser("provider-state", help="Print '<STATE> <usedPct>' for a single provider (hook helper)")
    pg.add_argument("provider")
    pg.set_defaults(func=cmd_provider_state)

    pd = sub.add_parser("doctor", help="Verify quota freshness and cross-harness installation")
    pd.add_argument("--json", action="store_true")
    pd.set_defaults(func=cmd_doctor)

    prp = sub.add_parser("replay", help="Shadow replay against recent statev2.sqlite delegations")
    prp.add_argument("--days", type=int, default=7)
    prp.add_argument("--limit", type=int, default=200)
    prp.add_argument("--json", action="store_true")
    prp.set_defaults(func=cmd_replay)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
