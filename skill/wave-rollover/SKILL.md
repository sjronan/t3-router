---
name: wave-rollover
description: "Automate wave-by-wave rollover of long goal builds in T3 Code: checkpoint state, write HANDOFF-wave-N.md, launch a fresh Wave N+1 master orchestrator on the best eligible lab (or pinned lab), verify it started, and settle this thread."
---

# Wave Rollover (Fresh Master Orchestrator Handoff)

Use this skill during multi-hour or multi-wave goal builds when the user opts into wave rollover (e.g., *"use wave-rollover"*, *"roll over by wave"*, or when continuing a `HANDOFF-wave-N.md` thread).

## 1. When to Roll Over
Trigger a rollover at the next clean wave/milestone boundary whenever **any** of these holds:
- **~40–50 children dispatched** in this thread, OR
- **~4–6 hours** of active orchestration, OR
- **2 compactions** have occurred (do not grind through a 3rd compaction), OR
- Your own subscription enters **`SCARCE` or `CRITICAL`** (per `quota_status`).

## 2. Hard Stop Conditions (Do NOT Roll Over — Ask the User Instead)
Stop and report to the user instead of launching Wave `N+1` if:
- All planned waves/goals are **DONE** (just report completion and settle if asked).
- `wave_number >= max_waves` (default `max_waves = 6` unless the user set a higher cap).
- Blocked on a **T1 decision** (prod deploy, billing/Stripe, auth/RLS/PHI, destructive shared-state op), human approval, missing secret, or 2 consecutive failed verification attempts on the same blocker.

## 3. Rollover Procedure (Strict Order)
1. **Drain in-flight children:** Wait for every active `delegate_task` child to finish, integrate/verify results, and call `quota_report_outcome` for each. Never roll over with orphaned children running.
2. **Checkpoint the repo:** Run covering checks on completed work and commit cleanly on the working branch (never leave broken or untracked half-edits). Record exact `git rev-parse --abbrev-ref HEAD`, `git rev-parse --short HEAD`, and any open PR URLs.
3. **Write the handoff file** under the owning project's git-ignored docs dir (never repo root):
   `<project>/workspace/docs/<topic>/HANDOFF-wave-<N>.md`
   Include ONLY high-signal state (target ≤80 lines):
   - **Wave:** `Wave <N> -> Wave <N+1>` (and `max_waves`)
   - **Workspace:** exact repo/worktree path, branch, HEAD SHA, open PRs
   - **User intent** — Preserve the original objective, the user's latest corrections, remaining acceptance criteria, and pending decisions. Mark superseded instructions as inactive.
   - **Boundaries** — Record current scope limits and prohibitions, plus any revoked permissions. Never infer approval or reuse revoked permissions.
   - **Done (verified):** bullet list with passing check commands & SHAs
   - **Next Wave Checklist:** exact ordered tasks for Wave `N+1` (plus remaining waves)
   - **Constraints / Charter:** `pinned_orchestrator` (if any), `exclude_providers`/`allow_providers`, merge policy (`full-stop` vs `full-send`), and non-obvious gotchas
4. **Pick the Wave `N+1` master orchestrator:**
   - Call `quota_status` (`t3_router` MCP) and `orchestrator_capabilities` (if not already called in this thread).
   - **Eligible orchestrators only:** `claudeAgent` (`claude-opus-5-6`), `claude-second` (`claude-opus-5-6`), `antigravity` (`gemini-4-neon`), `codex` (`gpt-6.3-astra`). **Never pick Grok or Muse as master orchestrator.**
   - **If the user pinned a lab** (e.g. *"orchestrate on Claude"* or *"Astra only"*): stay on that lab in a fresh thread (for Claude, choose whichever of `claudeAgent` or `claude-second` has more headroom unless excluded by charter).
   - **If unpinned** (or pinned sub is `SCARCE`/`CRITICAL` and the user allowed rotation): pick `recommendedOrchestrator` from `quota_status`.
5. **Launch Wave `N+1` via `t3_thread_launch`:**
   - `title`: `"<Project / Goal> · Wave <N+1>"`
   - `modelSelection`: `{ "instanceId": "<chosen providerInstanceId>", "model": "<chosen model>", "options": <default orchestrator effort> }`
   - `workspaceStrategy`:
     - If working in an existing worktree: `{ "type": "existing_worktree", "worktreePath": "<current worktree abs path>" }`
     - If working in project root: `{ "type": "root" }`
   - `delegatedFrom`: `{ "threadId": "<this threadId if known>", "title": "<this thread title>" }` (omit if unknown)
   - `message`: concise master brief telling Wave `N+1` to:
     1. Read `<abs path to HANDOFF-wave-N.md>` first.
     2. Follow `route-first` (batch parallel `delegate_task` calls in one turn, require ≤15-line child replies, call `quota_report_outcome`).
     3. Follow `wave-rollover` when Wave `N+1` finishes or hits a rollover trigger (carrying forward `wave_number = N+1`, `max_waves`, and all charter constraints).
6. **Verify Wave `N+1` actually started:**
   - Call `t3_thread_read` on the returned `threadId` to confirm the thread exists and its run started cleanly (not errored/rejected).
   - If launch failed, retry once on the next eligible orchestrator (reusing/updating `clientRequestId` as appropriate); if it still fails, do **not** settle — report the blocker to the user.
7. **Leave a breadcrumb and self-settle:**
   - Call `t3_thread_organize(action="settle")` (omit `threadId` to settle *this* thread at turn end).
   - In your final reply, include the new thread's verbatim clickable `link`, Wave `N` summary (commit SHA + completed count), and the handoff file path.
