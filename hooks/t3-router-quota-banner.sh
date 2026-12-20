#!/usr/bin/env bash
# Claude Code SessionStart / PostCompact hook: inject a compact live T3 quota board
# so long or compacted sessions keep current pacing & recommended orchestrator in view.
set +e
ROUTER="$HOME/bin/t3-route"
[ -x "$ROUTER" ] || exit 0
# Consume stdin so Claude Code never gets SIGPIPE
cat >/dev/null 2>&1
"$ROUTER" status --compact 2>/dev/null || true
exit 0
