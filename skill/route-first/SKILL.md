---
name: route-first
description: Use before spawning delegated subagents or parallel tasks in T3 Code to route work across subscriptions by tier, pacing, and expiring quota.
---

# Route-First (T3 Subscription Router)

Distribute delegated work across your configured T3 Code subscriptions (e.g. `codex`, `claudeAgent`, `claude-second`, `antigravity`, `muse`, `cursor`) using live quota and pacing instead of defaulting back to your own subscription.

## 1. Overhead Floor (Do NOT Delegate)
Keep work inline when any of these holds (unless independent cross-lab review is required):
- Finishes in ~3 tool calls or <5 minutes.
- The delegation brief would be longer than doing the work.
- Tight interactive edit/test loop with the user or heavy uncommitted local context (>30k tokens to re-read cold).

## 2. Classify the Subtask Tier (Quality Floor)
Routing may **upshift** a task onto a stronger model when that model's quota is `EXPIRING`, but never downgrades below the tier floor:
- **T1 (Judgment):** T1-stakes changes (prod/auth/billing/migrations), core architecture, hard root-cause debugging, final cross-lab review. Effort: `high`.
- **T2 (Build):** Multi-file features, integrations, test design, standard code review, deep research. Effort: `medium` (`high` only after a failed attempt).
- **T3 (Mechanical):** Single-file fixes, spec-driven unit tests, docs, refactors following a plan, summaries, triage. Effort: `low`–`medium` (never `high`).
- **T4 (Batch):** Bulk extraction, classification, large research sweeps. Effort: `low` / `minimal` (or local/low-cost batch lanes; subscriptions only if `EXPIRING`).

## 3. Ask the Router Before `delegate_task`
1. Call MCP tool `t3_router` -> `quota_route` (or CLI fallback `~/bin/t3-route pick --tier <T1-T4> --kind <build|review|research|mechanical|batch> --orchestrator <your-providerInstanceId> [--exclude-lab <lab>] [--count N]`):
   - Always pass your own `providerInstanceId` as `orchestrator` so your own subscription is preserved.
   - For reviews, pass `kind="review"` and `exclude_lab=<author_lab>` (`openai`, `anthropic`, `google`, `meta`, `xai`) — note Antigravity 3P Claude counts as `anthropic`.
   - For project charters that forbid or restrict specific accounts (e.g. excluding `claude-second`), pass `exclude_providers=["claude-second"]` or `allow_providers=[...]` up front instead of rejecting picks.
   - For parallel batches, pass `count=N` in one call so reservations spread children across behind-pace subscriptions instead of dogpiling one 5h cap.
   - For retries after a failed verification, pass `attempt=2` and `exclude_lane=<failed_laneId>` to escalate one quality tier on a different lane.
   - For tight multi-round follow-ups on the same diff (<5 min), pass `affinity_key="<repo>-<topic>"` to stay on the warm prompt cache unless that lane is `SCARCE`/`CRITICAL`.
2. Pass the returned `providerInstanceId`, `model`, and `options` verbatim into `delegate_task` (`target`).
   - Do **not** upgrade effort on upshifted tasks: upshift raises the *model*, keeping effort matched to the task tier.
   - Never self-delegate when your own subscription is `SCARCE` or `CRITICAL` unless the user explicitly overrides.
3. After completion or failure, call `quota_report_outcome(route_id, status="ok"|"error"|"rework"|"rejected", lane_id=...)` to release the reservation and feed the circuit breaker.

## 4. Orchestrator Hygiene (Keep Root Context Lean)
- **Batch dispatches in one turn:** When launching `N >= 2` independent children, call `quota_route(..., count=N)` once and fire all `N` `delegate_task` calls in a **single parallel turn** (not one per turn — cuts parent API calls by `N×`).
- **Require compact child replies (≤15 lines):** Include this line in every delegation brief:
  > *Cap your final reply to ≤15 lines: Line 1 = `DONE|PARTIAL|BLOCKED` + 1 sentence; 1–3 lines quoted proof; `Files changed:`; `Out of scope:` (≤3 bullets). Write verbose logs, diffs, or tables to a file and return only the path.*
- **Wave rollover for big builds:** After ~40–50 children, ~4–6h active, 2 compactions, or if your own subscription turns `SCARCE`/`CRITICAL`, use the `wave-rollover` skill to hand off to a fresh master orchestrator thread and self-settle.

## 5. Reviews (`sol-loop` / `council`) & Top-Level Threads
- Check `quota_status` before starting large sessions or heavy reviews. Master orchestrators are strictly **Claude Opus (`claudeAgent`/`claude-second`), Gemini 4 Neon, or GPT-6.3 Astra** (never Grok or Muse).
- If a pinned reviewer lab (`codex`) is `CRITICAL` (>=90% weekly), report that and either use `quota_route(tier="T1", kind="review", exclude_lab=<author_lab>)` or ask the user before overriding.
- Reset credits are surfaced as alerts in `quota_status` — do not invent busywork to burn a low-value credit.
