#!/usr/bin/env python3
"""Stdlib-only MCP stdio server exposing t3-router tools to all agent harnesses.

Tools:
  - quota_status: live pacing board, recommended orchestrator, and credit alerts
  - quota_route: deterministic target selection + in-flight reservation for delegate_task
  - quota_report_outcome: release reservation and record ok/error/rework/rejected outcome
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import router_core as rc  # noqa: E402

SERVER_NAME = "t3_router"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

SERVER_INSTRUCTIONS = (
    "T3 Subscription Router: live quota and pacing across your configured T3 Code subscriptions. "
    "Call quota_route before spawning delegated children (especially batches of 2+ or cross-lab reviews) "
    "so work flows to behind-pace / expiring subscriptions while preserving quality floors and the orchestrator's quota."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "quota_status",
        "description": (
            "Return live quota usage, reset times (PT), pacing states (EXPIRING/SURPLUS/ON-PACE/SCARCE/CRITICAL), "
            "recommended top-level orchestrator, and reset credit alerts across all 6 T3 subscriptions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": {
                    "type": "boolean",
                    "description": "If true, return a short 2-3 line summary.",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "quota_route",
        "description": (
            "Choose optimal T3 delegate_task target(s) for a work tier (T1-T4) while enforcing quality floors, "
            "orchestrator self-preservation, cross-lab review exclusion, in-flight reservations, and expiring-quota upshifts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tier": {
                    "type": "string",
                    "enum": ["T1", "T2", "T3", "T4"],
                    "description": (
                        "T1=frontier judgment/architecture/T1-stakes/final review; "
                        "T2=multi-file build/integration/standard review/deep research; "
                        "T3=single-file fix/tests/docs/summary/triage; "
                        "T4=batch extraction/classification/bulk sweep."
                    ),
                },
                "kind": {
                    "type": "string",
                    "enum": ["build", "review", "research", "mechanical", "batch"],
                    "default": "build",
                },
                "orchestrator": {
                    "type": "string",
                    "description": (
                        "Active parent thread providerInstanceId (codex, claudeAgent, claude-second, "
                        "antigravity, muse, cursor) so its own subscription is protected."
                    ),
                },
                "exclude_lab": {
                    "type": "string",
                    "enum": ["openai", "anthropic", "google", "meta", "xai"],
                    "description": "Lab to exclude (required for independent cross-lab reviews).",
                },
                "exclude_lane": {
                    "type": "string",
                    "description": "Optional laneId to skip (e.g. the lane that just failed on attempt 1).",
                },
                "exclude_providers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional providerInstanceId(s) to exclude (e.g. ['claude-second'] when a project charter restricts accounts).",
                },
                "allow_providers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional allowlist of providerInstanceId(s) eligible for this request.",
                },
                "attempt": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "default": 1,
                    "description": "Retry attempt number. attempt >= 2 escalates the quality tier by 1 (T4->T3->T2->T1).",
                },
                "affinity_key": {
                    "type": "string",
                    "description": "Optional short-TTL (5m) key (e.g. repo/feature slug) to keep sequential follow-ups on the same warm non-SCARCE lane.",
                },
                "count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 1,
                    "description": "Number of parallel child tasks to distribute across subscriptions.",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, compute picks without writing reservations to the ledger.",
                },
                "allow_critical": {
                    "type": "boolean",
                    "default": False,
                    "description": "Override CRITICAL (>=90% weekly) gate only if user explicitly requested it.",
                },
            },
            "required": ["tier"],
            "additionalProperties": False,
        },
    },
    {
        "name": "quota_report_outcome",
        "description": (
            "Record completion outcome for a routeId from quota_route. Releases the in-flight reservation "
            "and feeds the circuit breaker / rework tracker."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "route_id": {"type": "string", "description": "routeId returned by quota_route."},
                "status": {
                    "type": "string",
                    "enum": ["ok", "error", "failed", "timeout", "rework", "rejected"],
                },
                "lane_id": {"type": "string", "description": "Optional laneId (e.g. muse:muse-wonder-full-1.0)."},
                "notes": {"type": "string"},
            },
            "required": ["route_id", "status"],
            "additionalProperties": False,
        },
    },
]


def _handle_tool_call(name: str, args: dict[str, Any], config_path: Path | None = None) -> dict[str, Any]:
    cfg = rc.load_config(config_path)
    if name == "quota_status":
        snap = rc.load_quota_snapshot(cfg)
        report = rc.build_status_report(cfg, snap)
        text = rc.format_status_human(report, compact=bool(args.get("compact", False)))
        return {"content": [{"type": "text", "text": text}], "structuredContent": report}

    if name == "quota_route":
        snap = rc.load_quota_snapshot(cfg)
        tier = str(args.get("tier") or "")
        result = rc.pick_routes(
            cfg,
            snap,
            task_tier=tier,
            kind=str(args.get("kind") or "build"),
            orchestrator=args.get("orchestrator"),
            exclude_lab=args.get("exclude_lab"),
            exclude_lane=args.get("exclude_lane"),
            exclude_providers=args.get("exclude_providers"),
            allow_providers=args.get("allow_providers"),
            attempt=int(args.get("attempt") or 1),
            affinity_key=args.get("affinity_key"),
            count=int(args.get("count") or 1),
            dry_run=bool(args.get("dry_run", False)),
            allow_critical=bool(args.get("allow_critical", False)),
        )
        lines: list[str] = []
        for idx, p in enumerate(result["picks"], 1):
            opts_json = json.dumps(p.get("options", []))
            lines.append(
                f"[{idx}] target={{providerInstanceId: {p['providerInstanceId']!r}, "
                f"model: {p['model']!r}, options: {opts_json}}} "
                f"| state={p['state']} upshifted={p['upshifted']} score={p['score']} "
                f"| {p['reason']} | routeId={p['routeId']}"
            )
        if not lines:
            return {
                "content": [{"type": "text", "text": "No eligible route found under current gates."}],
                "structuredContent": result,
                "isError": True,
            }
        return {"content": [{"type": "text", "text": "\n".join(lines)}], "structuredContent": result}

    if name == "quota_report_outcome":
        entry = rc.record_outcome(
            cfg,
            route_id=str(args["route_id"]),
            status=str(args["status"]),
            lane_id=args.get("lane_id"),
            notes=args.get("notes"),
        )
        return {
            "content": [{"type": "text", "text": f"Recorded {entry['status']} for {entry['routeId']}"}],
            "structuredContent": entry,
        }

    return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}


def handle_rpc_request(req: dict[str, Any], config_path: Path | None = None) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no reply.
    if req_id is None and method in ("notifications/initialized", "notifications/cancelled", "initialized"):
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        proto = client_ver if isinstance(client_ver, str) and client_ver else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tname = params.get("name")
        targs = params.get("arguments") or {}
        if not isinstance(tname, str) or not isinstance(targs, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid tools/call parameters"},
            }
        try:
            res = _handle_tool_call(tname, targs, config_path=config_path)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_message(stream: Any) -> tuple[dict[str, Any] | None, bool]:
    """Read one JSON-RPC message; supports both NDJSON (MCP stdio) and Content-Length framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return json.loads(body.decode("utf-8")), True
        return json.loads(stripped.decode("utf-8")), False


def _write_message(stream: Any, msg: dict[str, Any], use_headers: bool) -> None:
    raw = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    if use_headers:
        stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(config_path: Path | None = None) -> int:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg, framed = _read_message(stdin)
        except Exception as exc:  # noqa: BLE001
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            _write_message(stdout, err, False)
            continue
        if msg is None:
            return 0
        resp = handle_rpc_request(msg, config_path=config_path)
        if resp is not None:
            _write_message(stdout, resp, framed)


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
