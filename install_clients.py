#!/usr/bin/env python3
"""Idempotent cross-harness installer for t3-router.

Installs:
  - MCP server `t3_router` in claude-c1, claude-c2, codex, grok, muse, agy, and T3 Antigravity config dirs
  - Synced 15-line routing stub (<!-- t3-router:begin --> ... <!-- t3-router:end -->) in all harness instructions
  - Shared `route-first` skill in all 5 skill directories
  - Claude Code hooks (`SessionStart`, `PostCompact`, `PreToolUse` on `Agent`) and tool allowlist in c1 & c2
  - Fixes T3 Antigravity's per-hash config dir (symlinks AGENTS.md and mcp_config.json to ~/.gemini/config/)

Safe by design:
  - Parses/validates every JSON and TOML file before writing
  - Creates a timestamped backup (<file>.bak-t3router-<ts>) before modifying any existing file
  - Writes atomically (tempfile + os.replace)
  - Idempotent: a second run makes zero changes
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent
MCP_SERVER_PATH = str(REPO / "mcp_server.py")
PYTHON_BIN = shutil.which("python3") or sys.executable
SERVER_KEY = "t3_router"
TOOLS = ["quota_status", "quota_route", "quota_report_outcome"]

MD_BEGIN = "<!-- t3-router:begin -->"
MD_END = "<!-- t3-router:end -->"
TOML_BEGIN = "# t3-router:begin (managed by t3-router/install_clients.py)"
TOML_END = "# t3-router:end"

HOOK_BANNER = "t3-router-quota-banner.sh"
HOOK_GUARD = "t3-router-self-spawn-guard.sh"


def tq(s: str) -> str:
    return json.dumps(s)


def read_text(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def backup_once(p: Path, ts: str, backed_up: set[Path], dry_run: bool) -> None:
    rp = Path(os.path.realpath(p))
    if rp in backed_up or not p.exists():
        return
    backed_up.add(rp)
    if dry_run:
        return
    bak = rp.with_name(f"{rp.name}.bak-t3router-{ts}")
    shutil.copy2(rp, bak)


def atomic_write(p: Path, content: str, ts: str, backed_up: set[Path], dry_run: bool) -> bool:
    old = read_text(p)
    if old == content:
        return False
    if dry_run:
        return True
    p.parent.mkdir(parents=True, exist_ok=True)
    # Write through symlink target if p is a symlink so we never break symlinks like ~/.claude-second/CLAUDE.md
    target = Path(os.path.realpath(p)) if p.is_symlink() else p
    backup_once(target, ts, backed_up, dry_run)
    fd, tmp_name = tempfile.mkstemp(prefix=".t3router-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        if target.exists():
            os.chmod(tmp_name, target.stat().st_mode)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return True


def upsert_marked(old: str | None, block: str, begin: str, end: str) -> str:
    if not old:
        return block
    i = old.find(begin)
    j = old.find(end)
    if i != -1 and j > i:
        end_pos = j + len(end)
        if old[end_pos : end_pos + 1] == "\n":
            end_pos += 1
        return old[:i] + block + old[end_pos:]
    if i != -1 or j != -1:
        raise ValueError(f"Unbalanced markers {begin} / {end}")
    sep = "" if old.endswith("\n\n") else ("\n" if old.endswith("\n") else "\n\n")
    return old + sep + block


def load_json_safe(p: Path, empty_ok: bool = False) -> tuple[str | None, dict[str, Any]]:
    txt = read_text(p)
    if txt is None:
        return None, {}
    if empty_ok and not txt.strip():
        return txt, {}
    obj = json.loads(txt)
    if not isinstance(obj, dict):
        raise ValueError(f"{p} is not a JSON object")
    return txt, obj


def dump_json(obj: dict[str, Any]) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def upsert_claude_hook(hooks: dict[str, Any], event: str, matcher: str | None, cmd: str, basename: str) -> None:
    entries = hooks.setdefault(event, [])
    for e in entries:
        if not isinstance(e, dict):
            continue
        for h in e.get("hooks", []):
            if isinstance(h, dict) and basename in str(h.get("command", "")):
                h["command"] = cmd
                if matcher is not None:
                    e["matcher"] = matcher
                return
    entry: dict[str, Any] = {"hooks": [{"type": "command", "command": cmd}]}
    if matcher is not None:
        entry = {"matcher": matcher, "hooks": [{"type": "command", "command": cmd}]}
    entries.append(entry)


def install_all(home: Path, dry_run: bool = False) -> list[str]:
    ts = dt.datetime.now().strftime("%Y%m%d%H%M%S")
    backed_up: set[Path] = set()
    changes: list[str] = []

    stub_text = (REPO / "rules" / "routing-stub.md").read_text(encoding="utf-8")
    if not stub_text.endswith("\n"):
        stub_text += "\n"
    skills_map = {
        "route-first": (REPO / "skill" / "route-first" / "SKILL.md").read_text(encoding="utf-8"),
        "wave-rollover": (REPO / "skill" / "wave-rollover" / "SKILL.md").read_text(encoding="utf-8"),
    }

    # 1. Install hooks into ~/.claude/hooks/
    claude_hooks_dir = home / ".claude" / "hooks"
    for hname in (HOOK_BANNER, HOOK_GUARD):
        src = REPO / "hooks" / hname
        dst = claude_hooks_dir / hname
        content = src.read_text(encoding="utf-8")
        if atomic_write(dst, content, ts, backed_up, dry_run):
            if not dry_run:
                os.chmod(dst, 0o755)
            changes.append(f"hook: {dst}")

    # 2. Claude c1 & c2 (.claude.json + settings.json + CLAUDE.md + skills)
    for cname, cfg_dir, mcp_path in [
        ("claude-c1", home / ".claude", home / ".claude.json"),
        ("claude-c2", home / ".claude-second", home / ".claude-second" / ".claude.json"),
    ]:
        if not cfg_dir.is_dir():
            continue
        if mcp_path.exists():
            _, obj = load_json_safe(mcp_path)
            new_obj = copy.deepcopy(obj)
            servers = new_obj.setdefault("mcpServers", {})
            servers[SERVER_KEY] = {
                "type": "stdio",
                "command": PYTHON_BIN,
                "args": [MCP_SERVER_PATH],
                "env": {},
            }
            if atomic_write(mcp_path, dump_json(new_obj), ts, backed_up, dry_run):
                changes.append(f"mcp({cname}): {mcp_path}")

        sp = cfg_dir / "settings.json"
        _, sobj = load_json_safe(sp, empty_ok=True)
        new_s = copy.deepcopy(sobj)
        allow = new_s.setdefault("permissions", {}).setdefault("allow", [])
        for t in TOOLS:
            perm = f"mcp__{SERVER_KEY}__{t}"
            if perm not in allow:
                allow.append(perm)
        hooks = new_s.setdefault("hooks", {})
        banner_cmd = str(claude_hooks_dir / HOOK_BANNER)
        guard_cmd = str(claude_hooks_dir / HOOK_GUARD)
        upsert_claude_hook(hooks, "SessionStart", "", banner_cmd, HOOK_BANNER)
        upsert_claude_hook(hooks, "PostCompact", "", banner_cmd, HOOK_BANNER)
        upsert_claude_hook(hooks, "PreToolUse", "Agent", guard_cmd, HOOK_GUARD)
        if atomic_write(sp, dump_json(new_s), ts, backed_up, dry_run):
            changes.append(f"settings({cname}): {sp}")

        md = cfg_dir / "CLAUDE.md"
        if md.exists():
            old_md = read_text(md)
            new_md = upsert_marked(old_md, stub_text, MD_BEGIN, MD_END)
            if atomic_write(md, new_md, ts, backed_up, dry_run):
                changes.append(f"rules({cname}): {md}")

        for sname, stext in skills_map.items():
            sk = cfg_dir / "skills" / sname / "SKILL.md"
            if atomic_write(sk, stext, ts, backed_up, dry_run):
                changes.append(f"skill({cname}/{sname}): {sk}")

    # 3. Codex (~/.codex/config.toml + AGENTS.md + skills)
    codex_dir = home / ".codex"
    if codex_dir.is_dir():
        ctoml = codex_dir / "config.toml"
        old_t = read_text(ctoml) or ""
        tomllib.loads(old_t)
        lines = [
            TOML_BEGIN,
            f"[mcp_servers.{SERVER_KEY}]",
            f"command = {tq(PYTHON_BIN)}",
            f"args = [{tq(MCP_SERVER_PATH)}]",
        ]
        for t in TOOLS:
            lines += ["", f"[mcp_servers.{SERVER_KEY}.tools.{t}]", 'approval_mode = "approve"']
        lines.append(TOML_END)
        new_t = upsert_marked(old_t, "\n".join(lines) + "\n", TOML_BEGIN, TOML_END)
        parsed = tomllib.loads(new_t)
        if parsed.get("mcp_servers", {}).get(SERVER_KEY, {}).get("args") != [MCP_SERVER_PATH]:
            raise RuntimeError(f"{ctoml}: validation failed after upsert")
        if atomic_write(ctoml, new_t, ts, backed_up, dry_run):
            changes.append(f"mcp(codex): {ctoml}")

        ca = codex_dir / "AGENTS.md"
        new_a = upsert_marked(read_text(ca), stub_text, MD_BEGIN, MD_END)
        if atomic_write(ca, new_a, ts, backed_up, dry_run):
            changes.append(f"rules(codex): {ca}")

        for sname, stext in skills_map.items():
            csk = codex_dir / "skills" / sname / "SKILL.md"
            if atomic_write(csk, stext, ts, backed_up, dry_run):
                changes.append(f"skill(codex/{sname}): {csk}")

    # 4. Grok (~/.grok/config.toml + ~/.grok/rules/t3-router.md)
    grok_dir = home / ".grok"
    if grok_dir.is_dir():
        gtoml = grok_dir / "config.toml"
        old_g = read_text(gtoml) or ""
        tomllib.loads(old_g)
        lines = [
            TOML_BEGIN,
            f"[mcp_servers.{SERVER_KEY}]",
            f"command = {tq(PYTHON_BIN)}",
            f"args = [{tq(MCP_SERVER_PATH)}]",
            TOML_END,
        ]
        new_g = upsert_marked(old_g, "\n".join(lines) + "\n", TOML_BEGIN, TOML_END)
        parsed = tomllib.loads(new_g)
        if parsed.get("mcp_servers", {}).get(SERVER_KEY, {}).get("args") != [MCP_SERVER_PATH]:
            raise RuntimeError(f"{gtoml}: validation failed after upsert")
        if atomic_write(gtoml, new_g, ts, backed_up, dry_run):
            changes.append(f"mcp(grok): {gtoml}")

        gr = grok_dir / "rules" / "t3-router.md"
        new_gr = upsert_marked(read_text(gr), stub_text, MD_BEGIN, MD_END)
        if atomic_write(gr, new_gr, ts, backed_up, dry_run):
            changes.append(f"rules(grok): {gr}")

    # 5. Muse (~/.config/muse/settings.json + AGENTS.md + skills)
    muse_dir = home / ".config" / "muse"
    if muse_dir.is_dir():
        ms = muse_dir / "settings.json"
        _, mobj = load_json_safe(ms, empty_ok=True)
        new_m = copy.deepcopy(mobj)
        new_m.setdefault("mcpServers", {})[SERVER_KEY] = {
            "type": "stdio",
            "command": PYTHON_BIN,
            "args": [MCP_SERVER_PATH],
            "env": {},
        }
        if atomic_write(ms, dump_json(new_m), ts, backed_up, dry_run):
            changes.append(f"mcp(muse): {ms}")

        ma = muse_dir / "AGENTS.md"
        new_ma = upsert_marked(read_text(ma), stub_text, MD_BEGIN, MD_END)
        if atomic_write(ma, new_ma, ts, backed_up, dry_run):
            changes.append(f"rules(muse): {ma}")

        for sname, stext in skills_map.items():
            msk = muse_dir / "skills" / sname / "SKILL.md"
            if atomic_write(msk, stext, ts, backed_up, dry_run):
                changes.append(f"skill(muse/{sname}): {msk}")

    # 6. Antigravity / Gemini (~/.gemini/config/* + ~/.gemini/antigravity-cli/settings.json + T3 Antigravity config dirs)
    gem_cfg = home / ".gemini" / "config"
    if gem_cfg.is_dir():
        amcp = gem_cfg / "mcp_config.json"
        _, aobj = load_json_safe(amcp, empty_ok=True)
        new_a = copy.deepcopy(aobj)
        new_a.setdefault("mcpServers", {})[SERVER_KEY] = {
            "command": PYTHON_BIN,
            "args": [MCP_SERVER_PATH],
            "env": {},
            "disabled": False,
        }
        if atomic_write(amcp, dump_json(new_a), ts, backed_up, dry_run):
            changes.append(f"mcp(agy): {amcp}")

        aa = gem_cfg / "AGENTS.md"
        new_aa = upsert_marked(read_text(aa), stub_text, MD_BEGIN, MD_END)
        if atomic_write(aa, new_aa, ts, backed_up, dry_run):
            changes.append(f"rules(agy): {aa}")

        for sname, stext in skills_map.items():
            ask = gem_cfg / "skills" / sname / "SKILL.md"
            if atomic_write(ask, stext, ts, backed_up, dry_run):
                changes.append(f"skill(agy/{sname}): {ask}")

        agy_settings = home / ".gemini" / "antigravity-cli" / "settings.json"
        if agy_settings.parent.is_dir():
            _, agy_obj = load_json_safe(agy_settings, empty_ok=True)
            new_agy = copy.deepcopy(agy_obj)
            allow = new_agy.setdefault("permissions", {}).setdefault("allow", [])
            for t in TOOLS:
                rule = f"mcp({SERVER_KEY}/{t})"
                if rule not in allow:
                    allow.append(rule)
            if atomic_write(agy_settings, dump_json(new_agy), ts, backed_up, dry_run):
                changes.append(f"permissions(agy): {agy_settings}")

        # Fix T3 Antigravity per-hash config dirs so they share AGENTS.md and mcp_config.json (just like skills/)
        t3_agy_root = home / ".t3" / "userdata" / "providers" / "antigravity"
        if t3_agy_root.is_dir():
            for hdir in sorted(t3_agy_root.iterdir()):
                cdir = hdir / "config"
                if not cdir.is_dir():
                    continue
                for fname, target in [("AGENTS.md", aa), ("mcp_config.json", amcp)]:
                    link_path = cdir / fname
                    if link_path.is_symlink() and Path(os.path.realpath(link_path)) == Path(os.path.realpath(target)):
                        continue
                    if not dry_run:
                        if link_path.exists() and not link_path.is_symlink():
                            if link_path.stat().st_size > 0:
                                backup_once(link_path, ts, backed_up, dry_run)
                            link_path.unlink()
                        elif link_path.is_symlink():
                            link_path.unlink()
                        os.symlink(str(target), str(link_path))
                    changes.append(f"t3-agy-link({hdir.name[:8]}): {link_path} -> {target}")

    return changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install t3-router MCP, skills, rules, and hooks across all harnesses")
    parser.add_argument("--dry-run", action="store_true", help="Report planned changes without modifying files")
    parser.add_argument("--home", default=str(Path.home()), help="Target home directory")
    args = parser.parse_args(argv)

    changes = install_all(Path(args.home), dry_run=args.dry_run)
    prefix = "[dry-run] " if args.dry_run else ""
    if not changes:
        print(f"{prefix}No changes needed (already up to date).")
    else:
        print(f"{prefix}Applied {len(changes)} change(s):")
        for c in changes:
            print(f"  - {c}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
