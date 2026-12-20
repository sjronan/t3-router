#!/usr/bin/env bash
# Claude Code PreToolUse hook (matcher: Agent).
# Checks whether the active Claude account is SCARCE or CRITICAL; if so, injects
# non-blocking additionalContext reminding the orchestrator to call quota_route
# and delegate cross-provider via T3 delegate_task instead of self-spawning.
set +e
command -v jq >/dev/null 2>&1 || exit 0
ROUTER="$HOME/bin/t3-route"
[ -x "$ROUTER" ] || exit 0

IN=$(cat 2>/dev/null)
[ -n "$IN" ] || exit 0

ACCT="claudeAgent"
case "${CLAUDE_CONFIG_DIR:-}" in
  *claude-second*) ACCT="claude-second" ;;
esac

read -r STATE USED < <("$ROUTER" provider-state "$ACCT" 2>/dev/null)
case "$STATE" in
  SCARCE|CRITICAL)
    MSG="Subscription guard: active account ${ACCT} is ${STATE} (${USED}% weekly used). Do not self-spawn routine subagents here. Call mcp__t3_router__quota_route(tier=..., orchestrator=\"${ACCT}\") and delegate via T3 delegate_task to a SURPLUS/EXPIRING subscription instead."
    jq -cn --arg m "$MSG" '{hookSpecificOutput:{hookEventName:"PreToolUse",additionalContext:$m}}'
    ;;
esac
exit 0
