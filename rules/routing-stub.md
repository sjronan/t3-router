<!-- t3-router:begin -->
## Subscription-Aware Delegation (`t3_router` MCP / `~/bin/t3-route`)
Keep your own subscription's tokens for orchestration; route delegated children across all 6 subscriptions (`codex`, `claudeAgent`, `claude-second`, `antigravity`, `muse`, `cursor`) by live quota and pacing.
- **Overhead floor:** Keep <3-tool-call tasks or tight interactive loops inline.
- **Batch & route before spawning:** For `N >= 2` independent children, call `quota_route(tier="T1"|"T2"|"T3"|"T4", kind=..., orchestrator="<your providerInstanceId>", count=N)` once (pass `exclude_providers`/`allow_providers` for project charters) and launch all `N` `delegate_task` calls in **one parallel turn** using the returned `target` verbatim.
- **Compact child replies (≤15 lines):** In every delegation brief, require ≤15-line replies (`DONE|PARTIAL|BLOCKED` + 1 sentence, 1–3 lines quoted proof, `Files changed`, `Out of scope`); write long logs/tables to a file and return the path.
- **Cross-lab reviews:** Pass `kind="review"` and `exclude_lab=<author_lab>` (Antigravity 3P Claude counts as `anthropic`). If a skill's pinned reviewer is `CRITICAL` (>=90% weekly), flag it and route to the next eligible lab unless the user overrides.
- **Self-preservation & effort:** Never self-delegate when your own subscription is `SCARCE` or `CRITICAL`. Never use `high`/`xhigh` effort on T3/T4 or fan-out children; upshifting raises the *model* on `EXPIRING` buckets, not the effort.
- **Close the loop & roll over:** Call `quota_report_outcome(route_id, status="ok"|"error"|"rework")` when each child finishes. On long goal builds (~40–50 children, 2 compactions, or `SCARCE`/`CRITICAL`), use the `wave-rollover` skill to hand off to a fresh master orchestrator (`Claude Opus`, `Gemini 4 Neon`, or `GPT-6.3 Astra` only — never Grok or Muse) and self-settle. See `route-first` and `wave-rollover` skills.
<!-- t3-router:end -->
