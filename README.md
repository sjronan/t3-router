# t3-router

**Deterministic, quota- and pacing-aware subscription router for [T3 Code](https://github.com/pingdotgg/t3code).**

> **Status:** Community MCP server & reference implementation (pure Python 3.12+ stdlib, zero external dependencies). Long-term, server-side dispatch routing inside T3 Code itself is the ideal home; `t3-router` solves the problem today across every harness T3 Code orchestrates.

---

## Why This Exists

When running multi-subscription workflows in T3 Code (Codex, Claude Max, Gemini/Antigravity, Muse, Grok), orchestrators naturally pile delegated work onto their own subscription:
- Native same-provider delegation is synchronous and inherits the parent's frontier model + effort.
- Quota usage and reset timers are invisible to the model at dispatch time.
- Static role rules in prose decay across long threads and compactions.

`t3-router` moves all pacing math out of prompts into a small deterministic Python engine exposed as both an **MCP stdio server** (`t3_router`) and a **CLI** (`t3-route`), reading T3 Code's own local quota caches (`~/.t3/caches/*.json`) and Antigravity's local quota endpoint (`127.0.0.1:3774/quota`).

---

## 7-Day Production Results

Measured over a full 7-day weekly reset cycle (`1,745` routed picks, `421.4M` non-cached fresh tokens, `75.1M` output tokens across 5 metered subscriptions, plus Antigravity Gemini/3P):

| Subscription | Pre-Router 24h (Fresh / Output) | 7-Day Post-Router (Fresh / Output) | Change |
|---|---:|---:|---|
| Codex | `57.0%` / `59.4%` | `16.6%` / `14.7%` | **3.4x–4.0x reduction** |
| Claude #1 | `34.1%` / `30.4%` | `30.7%` / `32.1%` | Steady |
| Claude #2 | `0.3%` / `0.2%` | `21.2%` / `25.4%` | Activated idle cap |
| Grok | `5.8%` / `7.6%` | `17.4%` / `19.1%` | **~3x increase** |
| Muse | `2.8%` / `2.5%` | `14.1%` / `8.7%` | **3.5x–5x increase** |

- All 5 metered subscriptions landed cleanly in a **14.1%–30.7%** fresh-token band across the week.
- Weekend weekly-reset boundaries flipped cleanly back to `ON-PACE` with zero stale-expiry lockups.
- Final 48h outcome hygiene: **86/86 outcomes with resolved `laneId`, 0 rework, and 2 errors** (both auto-gated by the `CRITICAL` bucket cap and circuit breaker).

---

## Key Design Principles

1. **Bucket-level pacing, not provider averages.** Separate weekly, 5-hour session, Fable, and Antigravity 3P shared buckets are each classified independently into `EXPIRING`, `SURPLUS`, `ON-PACE`, `SCARCE`, or `CRITICAL`.
2. **Task tiers (`T1`–`T4`) are quality floors.** Routing never downgrades below the requested tier. When a stronger model's bucket is `EXPIRING` (e.g., <=24h to reset with >=20% unused), `t3-router` upshifts the **model** while keeping **effort** matched to the task tier.
3. **Orchestrator self-preservation.** Passing `orchestrator="<your providerInstanceId>"` reserves headroom on the parent account and uses a two-stage fallback (relaxing `SCARCE` on other providers before ever falling back to self).
4. **Batch spreading via in-flight reservations.** Passing `count=N` records 15-minute TTL reservations in `~/.config/t3-router/ledger.jsonl` and applies a per-provider concurrency penalty so parallel children spread instead of dogpiling a single 5-hour window.
5. **Failure escalation, cache warmth, and charter filters.**
   - `attempt=2` + `exclude_lane` escalates one quality tier onto a different lane.
   - `affinity_key` keeps rapid sequential follow-ups (<5 min) on the warm prompt cache unless the lane is `SCARCE`/`CRITICAL` or errored.
   - `exclude_providers` / `allow_providers` enforce project charters cleanly up front.
   - Circuit breaker blocks any lane with >=2 errors in its last 3 dispatches within 1 hour (or high rework rate).
6. **Master orchestrator pool & wave rollover.** `recommendedOrchestrator` restricts top-level orchestration to frontier orchestrator-eligible lanes (`routing.json`), paired with an optional `wave-rollover` skill for fresh-thread handoffs on long builds.

---

## Quickstart

Requires Python 3.12+ (stdlib only) and T3 Code.

```bash
git clone https://github.com/sjronan/t3-router.git
cd t3-router

# Optional: symlink CLI into your PATH
mkdir -p ~/bin
ln -sf "$PWD/t3_route.py" ~/bin/t3-route
chmod +x t3_route.py mcp_server.py install_clients.py

# Customize providers/models without dirtying the repo (optional)
mkdir -p ~/.config/t3-router
cp routing.example.json ~/.config/t3-router/routing.json
# Edit ~/.config/t3-router/routing.json to match your T3 providerInstanceIds
```

Config resolution order: `--config <path>` -> `$T3_ROUTER_CONFIG` -> `~/.config/t3-router/routing.json` -> `./routing.json`.
Set `T3_ROUTER_TZ` (e.g. `America/New_York`, default `America/Los_Angeles`) to control display timezone.

### Install Across Harnesses (Optional)

`install_clients.py` idempotently registers the `t3_router` MCP server, synced 10-line routing stub, `route-first` / `wave-rollover` skills, and optional Claude Code hooks (`SessionStart` / `PostCompact` quota banner and `PreToolUse` self-spawn guard). It creates timestamped backups before touching any config file.

```bash
# Preview every file that would be touched
python3 install_clients.py --dry-run

# Apply
python3 install_clients.py

# Verify installation and live quota feeds
t3-route doctor
t3-route status
```

---

## MCP Tools (`mcp_server.py`)

| Tool | Purpose |
|---|---|
| `quota_status(compact?)` | Live per-bucket pacing board, reset times, recommended top-level orchestrator, and reset credit alerts. |
| `quota_route(tier, kind?, orchestrator?, exclude_lab?, exclude_lane?, exclude_providers?, allow_providers?, attempt?, affinity_key?, count?, dry_run?)` | Returns ready-to-pass T3 `delegate_task` target(s) (`providerInstanceId`, `model`, `options`), `routeId`, state, and score breakdown. |
| `quota_report_outcome(route_id, status, lane_id?, notes?)` | Releases the in-flight reservation and logs `ok` / `error` / `timeout` / `rework` / `rejected` (auto-resolving `laneId` from the matching pick if omitted). |

## CLI Usage (`t3-route`)

```bash
t3-route status [--compact] [--json]
t3-route pick --tier T2 --kind build --orchestrator codex --count 3
t3-route pick --tier T1 --kind review --orchestrator claudeAgent --exclude-lab anthropic
t3-route report --route-id rt-... --status ok
t3-route doctor
t3-route replay --hours 168   # Counterfactual replay against ~/.t3/userdata/statev2.sqlite
```

## Tests

```bash
pytest -q
```

## License

MIT — see [LICENSE](LICENSE).
