#!/usr/bin/env python3
"""Deterministic quota- and pacing-aware subscription router for T3 Code.

Pure Python 3.12 stdlib. Reads live provider quota caches from ~/.t3/caches/*.json
and Antigravity's local HTTP quota bridge (127.0.0.1:3774/quota), tracks short-TTL
in-flight reservations and dispatch outcomes in a JSONL ledger, and scores eligible
lanes per bucket while enforcing quality floors, orchestrator self-preservation,
and expiring-quota upshifting.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import math
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PT_TZ = ZoneInfo(os.environ.get("T3_ROUTER_TZ", "America/Los_Angeles"))
TIER_RANK = {"T1": 1, "T2": 2, "T3": 3, "T4": 4}
TIER_ESCALATE = {"T4": "T3", "T3": "T2", "T2": "T1", "T1": "T1"}
STATE_ORDER = {"EXPIRING": 0, "SURPLUS": 1, "ON-PACE": 2, "SCARCE": 3, "CRITICAL": 4}
STATE_BASE_SCORE = {
    "EXPIRING": -60.0,
    "SURPLUS": -20.0,
    "ON-PACE": 0.0,
    "SCARCE": 50.0,
    "CRITICAL": 1000.0,
}

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "routing.json"
USER_CONFIG_PATH = Path.home() / ".config" / "t3-router" / "routing.json"


def expand_path(raw: str | Path) -> Path:
    return Path(os.path.expanduser(str(raw)))


def parse_iso_utc(raw: str | None) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def fmt_pt(ts: dt.datetime | None) -> str | None:
    if ts is None:
        return None
    local = ts.astimezone(PT_TZ)
    return local.strftime("%a %b %d %I:%M %p %Z")


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    if config_path is not None:
        path = config_path
    elif os.environ.get("T3_ROUTER_CONFIG"):
        path = expand_path(os.environ["T3_ROUTER_CONFIG"])
    elif USER_CONFIG_PATH.exists():
        path = USER_CONFIG_PATH
    else:
        path = DEFAULT_CONFIG_PATH
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict) or "lanes" not in cfg or "providers" not in cfg:
        raise ValueError(f"Invalid routing config: {path}")
    return cfg


@dataclass
class BucketState:
    provider: str
    bucket_id: str
    kind: str  # "session" | "weekly" | "monthly" | "other"
    label: str
    used_pct: float
    reserved_pct: float
    effective_used_pct: float
    headroom_pct: float
    window_duration_mins: float
    resets_at: dt.datetime | None
    hours_left: float | None
    elapsed_pct: float | None
    slack_pct: float | None
    need_rate_pct_per_hr: float | None
    state: str  # EXPIRING | SURPLUS | ON-PACE | SCARCE | CRITICAL
    stale: bool
    age_minutes: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "bucketId": self.bucket_id,
            "kind": self.kind,
            "label": self.label,
            "usedPercent": round(self.used_pct, 2),
            "reservedPercent": round(self.reserved_pct, 2),
            "effectiveUsedPercent": round(self.effective_used_pct, 2),
            "headroomPercent": round(self.headroom_pct, 2),
            "resetsAtUtc": self.resets_at.isoformat() if self.resets_at else None,
            "resetsAtPt": fmt_pt(self.resets_at),
            "hoursLeft": round(self.hours_left, 2) if self.hours_left is not None else None,
            "elapsedPercent": round(self.elapsed_pct, 2) if self.elapsed_pct is not None else None,
            "slackPercent": round(self.slack_pct, 2) if self.slack_pct is not None else None,
            "needRatePctPerHr": round(self.need_rate_pct_per_hr, 2)
            if self.need_rate_pct_per_hr is not None
            else None,
            "state": self.state,
            "stale": self.stale,
            "ageMinutes": round(self.age_minutes, 1) if self.age_minutes is not None else None,
        }


@dataclass
class CreditAlert:
    provider: str
    credit_id: str
    label: str
    available_count: int
    expires_at: dt.datetime | None
    hours_to_expiry: float | None
    current_rebate_pct: float
    recommendation: str  # REDEEM_WORTHWHILE | MONITOR | LOW_VALUE_LET_LAPSE

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "creditId": self.credit_id,
            "label": self.label,
            "availableCount": self.available_count,
            "expiresAtPt": fmt_pt(self.expires_at),
            "hoursToExpiry": round(self.hours_to_expiry, 1) if self.hours_to_expiry is not None else None,
            "currentRebatePct": round(self.current_rebate_pct, 1),
            "recommendation": self.recommendation,
        }


@dataclass
class QuotaSnapshot:
    captured_at: dt.datetime
    buckets: dict[tuple[str, str], BucketState] = field(default_factory=dict)
    provider_ages_min: dict[str, float | None] = field(default_factory=dict)
    provider_errors: dict[str, str] = field(default_factory=dict)
    credit_alerts: list[CreditAlert] = field(default_factory=list)
    active_reservations_by_provider: dict[str, int] = field(default_factory=dict)
    lane_health: dict[str, dict[str, Any]] = field(default_factory=dict)
    warm_affinity_lanes: dict[str, str] = field(default_factory=dict)


def _default_duration_mins(kind: str) -> float:
    if kind == "session":
        return 300.0
    if kind == "weekly":
        return 10080.0
    if kind == "monthly":
        return 43200.0
    return 10080.0


def read_ledger_entries(ledger_path: Path, lookback_hours: float = 24.0, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    if not ledger_path.exists():
        return []
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now_dt - dt.timedelta(hours=lookback_hours)
    out: list[dict[str, Any]] = []
    try:
        with open(ledger_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = parse_iso_utc(rec.get("ts"))
                if ts is not None and ts >= cutoff:
                    out.append(rec)
    except OSError:
        return []
    return out


def append_ledger_entry(ledger_path: Path, entry: dict[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(entry, ensure_ascii=False) + "\n"
    with open(ledger_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(raw)
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def compute_active_reservations(
    entries: list[dict[str, Any]],
    now: dt.datetime,
    ttl_minutes: float,
    affinity_ttl_minutes: float = 5.0,
) -> tuple[dict[tuple[str, str], float], dict[str, int], dict[str, dict[str, Any]], dict[str, str]]:
    """Return (reserved_pct_by_bucket, active_count_by_provider, lane_health, warm_affinity_lanes)."""
    completed_ids: set[str] = set()
    bad_route_ids: set[str] = set()
    recent_outcomes: dict[str, list[tuple[dt.datetime, str]]] = {}

    pick_lane_by_id: dict[str, str] = {}
    for rec in entries:
        if rec.get("event") == "pick":
            rid = rec.get("routeId")
            lid = rec.get("laneId")
            if isinstance(rid, str) and rid and isinstance(lid, str) and lid:
                pick_lane_by_id[rid] = lid

    for rec in entries:
        if rec.get("event") == "outcome":
            rid = rec.get("routeId")
            status = str(rec.get("status", "")).lower()
            if isinstance(rid, str) and rid:
                completed_ids.add(rid)
                if status in ("error", "failed", "timeout", "rework", "rejected"):
                    bad_route_ids.add(rid)
            lid = rec.get("laneId") or (pick_lane_by_id.get(rid) if isinstance(rid, str) else None)
            ts = parse_iso_utc(rec.get("ts")) or now
            # Charter/user overrides ("rejected") release reservations & clear affinity
            # but are not lane health failures.
            if isinstance(lid, str) and lid and status and status != "rejected":
                recent_outcomes.setdefault(lid, []).append((ts, status))

    reserved_by_bucket: dict[tuple[str, str], float] = {}
    active_by_provider: dict[str, int] = {}
    warm_affinity_ts: dict[str, tuple[dt.datetime, str]] = {}
    cutoff = now - dt.timedelta(minutes=ttl_minutes)
    affinity_cutoff = now - dt.timedelta(minutes=affinity_ttl_minutes)

    for rec in entries:
        if rec.get("event") != "pick" or rec.get("dryRun"):
            continue
        rid = rec.get("routeId")
        ts = parse_iso_utc(rec.get("ts"))
        if ts is None:
            continue

        # Track most recent healthy lane per affinityKey within affinity TTL.
        akey = rec.get("affinityKey")
        lid = rec.get("laneId")
        if (
            isinstance(akey, str)
            and akey
            and isinstance(lid, str)
            and lid
            and ts >= affinity_cutoff
            and (not isinstance(rid, str) or rid not in bad_route_ids)
        ):
            prev = warm_affinity_ts.get(akey)
            if prev is None or ts >= prev[0]:
                warm_affinity_ts[akey] = (ts, lid)

        if isinstance(rid, str) and rid in completed_ids:
            continue
        if ts < cutoff:
            continue
        est_cost = float(rec.get("estimatedCostPct") or 0.0)
        prov = rec.get("providerInstanceId")
        if isinstance(prov, str) and prov:
            active_by_provider[prov] = active_by_provider.get(prov, 0) + 1
        for pair in rec.get("buckets") or []:
            if isinstance(pair, list) and len(pair) == 2:
                key = (str(pair[0]), str(pair[1]))
                reserved_by_bucket[key] = reserved_by_bucket.get(key, 0.0) + est_cost

    lane_health: dict[str, dict[str, Any]] = {}
    hour_ago = now - dt.timedelta(hours=1)
    for lid, items in recent_outcomes.items():
        items.sort(key=lambda x: x[0])
        last_hour = [s for ts, s in items if ts >= hour_ago]
        last3 = last_hour[-3:]
        err_last3 = sum(1 for s in last3 if s in ("error", "failed", "timeout"))
        rework_count = sum(1 for _, s in items if s == "rework")
        total = len(items)
        lane_health[lid] = {
            "total": total,
            "errorsLast3In1h": err_last3,
            "reworkRate": (rework_count / total) if total else 0.0,
        }

    warm_affinity_lanes = {k: v[1] for k, v in warm_affinity_ts.items()}
    return reserved_by_bucket, active_by_provider, lane_health, warm_affinity_lanes


def classify_bucket(
    provider: str,
    bucket_id: str,
    kind: str,
    label: str,
    used_pct: float,
    reserved_pct: float,
    window_duration_mins: float,
    resets_at: dt.datetime | None,
    stale: bool,
    age_minutes: float | None,
    now: dt.datetime,
    settings: dict[str, Any],
) -> BucketState:
    eff_used = min(100.0, max(0.0, used_pct + reserved_pct))
    headroom = max(0.0, 100.0 - eff_used)
    hours_left: float | None = None
    elapsed_pct: float | None = None
    slack_pct: float | None = None
    need_rate: float | None = None

    if resets_at is not None:
        raw_secs = (resets_at - now).total_seconds()
        if raw_secs <= 0:
            # Window reset timestamp already passed before cache refreshed: old quota expired,
            # new window just opened. Never keep treating a past-reset cache as EXPIRING.
            stale = True
            dur_hours = max(1.0, window_duration_mins / 60.0)
            hours_left = dur_hours
            elapsed_pct = 0.0
            eff_used = 0.0
            headroom = 100.0
            slack_pct = 0.0
            need_rate = headroom / dur_hours
        else:
            hours_left = raw_secs / 3600.0
            dur_hours = max(1.0, window_duration_mins / 60.0)
            elapsed_pct = min(100.0, max(0.0, 100.0 * (1.0 - hours_left / dur_hours)))
            slack_pct = elapsed_pct - eff_used
            need_rate = headroom / max(hours_left, 0.25)
    else:
        # Untouched rolling bucket without reset timestamp (e.g., Antigravity 3P at 0.0%).
        slack_pct = (18.0 - eff_used)

    weekly_crit = float(settings.get("weekly_critical_pct", 90.0))
    session_crit = float(settings.get("session_critical_pct", 85.0))
    exp_hours = float(settings.get("expiring_hours_threshold", 24.0))
    exp_headroom = float(settings.get("expiring_min_headroom_pct", 20.0))
    surplus_slack = float(settings.get("surplus_slack_threshold", 10.0))
    scarce_slack = float(settings.get("scarce_slack_threshold", -10.0))

    if kind == "session":
        if eff_used >= session_crit:
            state = "CRITICAL"
        elif stale:
            state = "ON-PACE"
        elif slack_pct is not None and slack_pct >= surplus_slack:
            state = "SURPLUS"
        elif slack_pct is not None and slack_pct <= scarce_slack:
            state = "SCARCE"
        else:
            state = "ON-PACE"
    else:
        if eff_used >= weekly_crit:
            state = "CRITICAL"
        elif stale:
            state = "ON-PACE"
        elif (
            hours_left is not None
            and ((hours_left <= exp_hours and headroom >= exp_headroom) or (hours_left <= 6.0 and headroom >= 10.0))
        ):
            state = "EXPIRING"
        elif slack_pct is not None and slack_pct >= surplus_slack:
            state = "SURPLUS"
        elif slack_pct is not None and slack_pct <= scarce_slack:
            state = "SCARCE"
        else:
            state = "ON-PACE"

    return BucketState(
        provider=provider,
        bucket_id=bucket_id,
        kind=kind,
        label=label,
        used_pct=used_pct,
        reserved_pct=reserved_pct,
        effective_used_pct=eff_used,
        headroom_pct=headroom,
        window_duration_mins=window_duration_mins,
        resets_at=resets_at,
        hours_left=hours_left,
        elapsed_pct=elapsed_pct,
        slack_pct=slack_pct,
        need_rate_pct_per_hr=need_rate,
        state=state,
        stale=stale,
        age_minutes=age_minutes,
    )


def _fetch_http_json(url: str, timeout: float = 8.5) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_unused_window_body(text: str) -> bool:
    return "server_sent_no_usage" in text.lower()


def _extract_credit_alerts(
    provider: str,
    reset_credits: dict[str, Any] | None,
    primary_used_pct: float,
    bucket_used_map: dict[str, float],
    now: dt.datetime,
    bucket_hours_left_map: dict[str, float | None] | None = None,
    primary_hours_left: float | None = None,
) -> list[CreditAlert]:
    if not isinstance(reset_credits, dict):
        return []
    hrs_map = bucket_hours_left_map or {}
    alerts: list[CreditAlert] = []
    options = reset_credits.get("options")
    if isinstance(options, list) and options:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            cnt = int(opt.get("availableCount") or 0)
            if cnt <= 0:
                continue
            exp = parse_iso_utc(opt.get("expiresAt"))
            hrs = (exp - now).total_seconds() / 3600.0 if exp else None
            cid = str(opt.get("creditId") or "reset")
            label = str(opt.get("label") or cid)
            is_fable = "fable" in cid.lower() or "fable" in label.lower()
            rebate_pct = bucket_used_map.get("seven_day_fable", primary_used_pct) if is_fable else primary_used_pct
            win_hrs = hrs_map.get("seven_day_fable", primary_hours_left) if is_fable else primary_hours_left
            rec = _credit_recommendation(rebate_pct, hrs, window_hours_left=win_hrs)
            alerts.append(CreditAlert(provider, cid, label, cnt, exp, hrs, rebate_pct, rec))
    else:
        cnt = int(reset_credits.get("availableCount") or 0)
        if cnt > 0:
            exp = parse_iso_utc(reset_credits.get("nextExpiresAt"))
            hrs = (exp - now).total_seconds() / 3600.0 if exp else None
            cid = str(reset_credits.get("nextCreditId") or "weekly_reset")
            rec = _credit_recommendation(primary_used_pct, hrs, window_hours_left=primary_hours_left)
            alerts.append(CreditAlert(provider, cid, "Weekly reset credit", cnt, exp, hrs, primary_used_pct, rec))
    return alerts


def _credit_recommendation(
    used_pct: float,
    hours_to_expiry: float | None,
    window_hours_left: float | None = None,
) -> str:
    if used_pct >= 75.0:
        if window_hours_left is not None and window_hours_left <= 2.0:
            return "WAIT_FOR_AUTO_RESET"
        return "REDEEM_WORTHWHILE"
    if hours_to_expiry is not None and hours_to_expiry <= 72.0 and used_pct < 30.0:
        return "LOW_VALUE_LET_LAPSE"
    return "MONITOR"


def load_quota_snapshot(
    cfg: dict[str, Any],
    now: dt.datetime | None = None,
    raw_provider_payloads: dict[str, dict[str, Any]] | None = None,
    ledger_entries: list[dict[str, Any]] | None = None,
) -> QuotaSnapshot:
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    settings = cfg.get("settings", {})
    stale_min = float(settings.get("stale_after_minutes", 30.0))
    cache_dir = expand_path(settings.get("cache_dir", "~/.t3/caches"))
    ledger_path = expand_path(settings.get("ledger_path", "~/.config/t3-router/ledger.jsonl"))
    ttl_min = float(settings.get("reservation_ttl_minutes", 15.0))
    aff_ttl_min = float(settings.get("affinity_ttl_minutes", 5.0))

    entries = ledger_entries if ledger_entries is not None else read_ledger_entries(ledger_path, now=now_dt)
    reserved_by_bucket, active_by_provider, lane_health, warm_affinity = compute_active_reservations(
        entries, now_dt, ttl_min, affinity_ttl_minutes=aff_ttl_min
    )

    snap = QuotaSnapshot(
        captured_at=now_dt,
        active_reservations_by_provider=active_by_provider,
        lane_health=lane_health,
        warm_affinity_lanes=warm_affinity,
    )

    for prov_id, pmeta in cfg.get("providers", {}).items():
        source = pmeta.get("source")
        if source == "t3_cache":
            payload: dict[str, Any] | None = None
            if raw_provider_payloads is not None:
                payload = raw_provider_payloads.get(prov_id)
            else:
                cfile = cache_dir / str(pmeta.get("cache_file", f"{prov_id}.json"))
                try:
                    with open(cfile, "r", encoding="utf-8") as fh:
                        payload = json.load(fh)
                except (OSError, ValueError) as exc:
                    snap.provider_errors[prov_id] = f"cache read failed: {exc}"
                    snap.provider_ages_min[prov_id] = None
                    continue

            if not isinstance(payload, dict):
                snap.provider_errors[prov_id] = "missing cache payload"
                snap.provider_ages_min[prov_id] = None
                continue

            ul = payload.get("usageLimits")
            if not isinstance(ul, dict) or not isinstance(ul.get("windows"), list):
                snap.provider_errors[prov_id] = "cache missing usageLimits.windows"
                snap.provider_ages_min[prov_id] = None
                continue

            checked = parse_iso_utc(ul.get("checkedAt")) or parse_iso_utc(payload.get("checkedAt"))
            age_min = ((now_dt - checked).total_seconds() / 60.0) if checked else None
            stale = age_min is None or age_min > stale_min
            snap.provider_ages_min[prov_id] = age_min

            primary_id = pmeta.get("primary_weekly_bucket")
            primary_used = 0.0
            primary_hours_left: float | None = None
            bucket_used_map: dict[str, float] = {}
            bucket_hours_left_map: dict[str, float | None] = {}
            for w in ul["windows"]:
                if not isinstance(w, dict):
                    continue
                bid = str(w.get("id") or "")
                if not bid:
                    continue
                kind = str(w.get("kind") or "weekly")
                label = str(w.get("label") or bid)
                used = float(w.get("usedPercent") or 0.0)
                dur = float(w.get("windowDurationMins") or _default_duration_mins(kind))
                resets = parse_iso_utc(w.get("resetsAt"))
                res_pct = reserved_by_bucket.get((prov_id, bid), 0.0)
                bs = classify_bucket(
                    prov_id, bid, kind, label, used, res_pct, dur, resets, stale, age_min, now_dt, settings
                )
                snap.buckets[(prov_id, bid)] = bs
                bucket_used_map[bid] = used
                bucket_hours_left_map[bid] = bs.hours_left
                if bid == primary_id:
                    primary_used = used
                    primary_hours_left = bs.hours_left

            snap.credit_alerts.extend(
                _extract_credit_alerts(
                    prov_id,
                    ul.get("resetCredits"),
                    primary_used,
                    bucket_used_map,
                    now_dt,
                    bucket_hours_left_map=bucket_hours_left_map,
                    primary_hours_left=primary_hours_left,
                )
            )

        elif source in ("http_antigravity", "http_quota"):
            payload = None
            unused_window = False
            if raw_provider_payloads is not None:
                payload = raw_provider_payloads.get(prov_id)
                if isinstance(payload, dict) and _is_unused_window_body(str(payload.get("error") or "")):
                    unused_window = True
            else:
                url = str(
                    pmeta.get("quota_url")
                    or settings.get("antigravity_quota_url", "http://127.0.0.1:3774/quota")
                )
                try:
                    payload = _fetch_http_json(url)
                    if isinstance(payload, dict) and _is_unused_window_body(str(payload.get("error") or "")):
                        unused_window = True
                except urllib.error.HTTPError as exc:
                    body = ""
                    try:
                        body = exc.read().decode("utf-8", errors="replace")
                    except OSError:
                        pass
                    if _is_unused_window_body(body):
                        unused_window = True
                    else:
                        snap.provider_errors[prov_id] = f"quota bridge error: {exc}"
                        snap.provider_ages_min[prov_id] = None
                        continue
                except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                    snap.provider_errors[prov_id] = f"quota bridge error: {exc}"
                    snap.provider_ages_min[prov_id] = None
                    continue

            if unused_window:
                # Provider has not been used yet in the new window; treat configured buckets as fresh 0% used.
                seen_bids: list[str] = []
                primary_bid = pmeta.get("primary_weekly_bucket")
                if isinstance(primary_bid, str) and primary_bid:
                    seen_bids.append(primary_bid)
                for lane in cfg.get("lanes", []):
                    for bprov, bid in lane.get("buckets", []):
                        if bprov == prov_id and bid not in seen_bids:
                            seen_bids.append(str(bid))
                age_min = 0.0
                snap.provider_ages_min[prov_id] = age_min
                for bid in seen_bids or ["weekly"]:
                    kind = "session" if ("session" in bid.lower() or "5h" in bid.lower()) else "weekly"
                    dur = _default_duration_mins(kind)
                    res_pct = reserved_by_bucket.get((prov_id, bid), 0.0)
                    bs = classify_bucket(
                        prov_id,
                        bid,
                        kind,
                        f"{bid.title()} (unused window)",
                        0.0,
                        res_pct,
                        dur,
                        None,
                        False,
                        age_min,
                        now_dt,
                        settings,
                    )
                    snap.buckets[(prov_id, bid)] = bs
                continue

            if not isinstance(payload, dict):
                snap.provider_errors[prov_id] = "invalid quota payload"
                snap.provider_ages_min[prov_id] = None
                continue

            accounts = [a for a in (payload.get("accounts") or []) if isinstance(a, dict)]
            # Multi-account hubs: keep only this provider's account when identified.
            own = [a for a in accounts if a.get("providerInstanceId") == prov_id]
            windows: list[dict[str, Any]] = []
            for acct in own or accounts:
                if isinstance(acct.get("windows"), list):
                    windows.extend(w for w in acct["windows"] if isinstance(w, dict))
            if not windows:
                snap.provider_errors[prov_id] = "quota bridge returned no windows"
                snap.provider_ages_min[prov_id] = None
                continue

            age_min = 0.0
            snap.provider_ages_min[prov_id] = age_min
            for w in windows:
                bid = str(w.get("id") or "")
                if not bid:
                    continue
                kind = str(w.get("kind") or ("session" if "5h" in bid else "weekly"))
                label = str(w.get("label") or bid)
                used = float(w.get("usedPercent") or 0.0)
                dur = float(w.get("windowDurationMins") or _default_duration_mins(kind))
                resets = parse_iso_utc(w.get("resetsAt"))
                res_pct = reserved_by_bucket.get((prov_id, bid), 0.0)
                bs = classify_bucket(
                    prov_id, bid, kind, label, used, res_pct, dur, resets, False, age_min, now_dt, settings
                )
                snap.buckets[(prov_id, bid)] = bs

    return snap


def _evaluate_lane(
    lane: dict[str, Any],
    snap: QuotaSnapshot,
    cfg: dict[str, Any],
    task_tier: str,
    kind: str,
    orchestrator: str | None,
    exclude_lab: str | None,
    batch_size: int,
    allow_critical: bool,
    allow_scarce: bool = False,
    exclude_lanes: set[str] | None = None,
    exclude_providers: set[str] | None = None,
    allow_providers: set[str] | None = None,
    warm_lane_id: str | None = None,
    extra_reservations: dict[tuple[str, str], float] | None = None,
    extra_concurrency: dict[str, int] | None = None,
) -> tuple[bool, float, dict[str, Any]]:
    """Return (eligible, score, detail). Lower score = better."""
    settings = cfg.get("settings", {})
    lane_id = lane["id"]
    prov = lane["providerInstanceId"]
    lane_tier = lane["tier"]
    lane_lab = lane["lab"]

    # 0. Explicit lane / provider filters (retries, project charters).
    if exclude_lanes and lane_id in exclude_lanes:
        return False, math.inf, {"laneId": lane_id, "blocked": "excluded lane (retry/override)"}
    if exclude_providers and prov in exclude_providers:
        return False, math.inf, {"laneId": lane_id, "blocked": f"excluded provider ({prov})"}
    if allow_providers and prov not in allow_providers:
        return False, math.inf, {"laneId": lane_id, "blocked": f"provider not in allow_providers ({prov})"}

    # 1. Quality floor check (lower rank number = stronger tier).
    task_rank = TIER_RANK[task_tier]
    lane_rank = TIER_RANK[lane_tier]
    if lane_rank > task_rank:
        # Allow T2 review_eligible_t1 (e.g. gpt-6.2-sol) for T1 reviews.
        if not (task_tier == "T1" and kind == "review" and lane.get("review_eligible_t1")):
            return False, math.inf, {"laneId": lane_id, "blocked": f"below quality floor ({lane_tier} < {task_tier})"}

    # 2. T1-only models (Astra, Fable) are never used for non-T1 tasks unless explicitly upshifted on EXPIRING.
    t1_only = bool(lane.get("t1_only", False))

    # 3. Cross-lab exclusion (for reviews / council).
    if exclude_lab and lane_lab == exclude_lab:
        return False, math.inf, {"laneId": lane_id, "blocked": f"excluded lab ({lane_lab})"}

    # 4. Health / circuit breaker check.
    health = snap.lane_health.get(lane_id) or {}
    if health.get("errorsLast3In1h", 0) >= 2:
        return False, math.inf, {"laneId": lane_id, "blocked": "circuit breaker (>=2 errors in last 3 dispatches)"}
    rework_demote = float(settings.get("rework_demote_threshold", 0.25))
    rework_min = int(settings.get("rework_min_samples", 8))
    if health.get("total", 0) >= rework_min and health.get("reworkRate", 0.0) > rework_demote:
        return False, math.inf, {"laneId": lane_id, "blocked": f"rework rate {health['reworkRate']:.0%} > {rework_demote:.0%}"}

    # 5. Gather every charged bucket for this lane.
    bucket_states: list[BucketState] = []
    any_stale = False
    for bprov, bid in lane.get("buckets", []):
        bs = snap.buckets.get((bprov, bid))
        if bs is None:
            # Missing bucket -> treat as stale ON-PACE (never silently skip or self-delegate blindly).
            any_stale = True
            bs = classify_bucket(
                bprov, bid, "weekly", f"{bprov}:{bid} (unknown)", 50.0, 0.0, 10080.0, None, True, None, snap.captured_at, settings
            )
        if extra_reservations and (bprov, bid) in extra_reservations:
            add_res = extra_reservations[(bprov, bid)]
            bs = classify_bucket(
                bs.provider,
                bs.bucket_id,
                bs.kind,
                bs.label,
                bs.used_pct,
                bs.reserved_pct + add_res,
                bs.window_duration_mins,
                bs.resets_at,
                bs.stale,
                bs.age_minutes,
                snap.captured_at,
                settings,
            )
        if bs.stale:
            any_stale = True
        bucket_states.append(bs)

    weekly_buckets = [b for b in bucket_states if b.kind != "session"]
    session_buckets = [b for b in bucket_states if b.kind == "session"]

    # Hard gates across all charged buckets.
    session_batch_block = float(settings.get("session_batch_block_pct", 80.0))
    for bs in bucket_states:
        if bs.state == "CRITICAL" and not allow_critical:
            return False, math.inf, {
                "laneId": lane_id,
                "state": "CRITICAL",
                "blocked": f"bucket {bs.provider}:{bs.bucket_id} is CRITICAL ({bs.effective_used_pct:.1f}% used)",
            }
        if bs.kind == "session" and (kind == "batch" or batch_size >= 4) and bs.effective_used_pct >= session_batch_block:
            return False, math.inf, {
                "laneId": lane_id,
                "state": "SCARCE",
                "blocked": f"5h session bucket >= {session_batch_block:.0f}% ({bs.effective_used_pct:.1f}%) for batch",
            }

    # Determine binding weekly state (worst state across charged weekly/model buckets).
    if weekly_buckets:
        binding = max(weekly_buckets, key=lambda b: (STATE_ORDER[b.state], -(b.slack_pct or 0.0)))
    else:
        binding = max(bucket_states, key=lambda b: (STATE_ORDER[b.state], -(b.slack_pct or 0.0)))

    lane_state = binding.state
    if any_stale and lane_state in ("EXPIRING", "SURPLUS"):
        # Stale data disables quota-driven upshifts and surplus boosts.
        lane_state = "ON-PACE"

    # Guard T1-only models (Astra, Fable) from absorbing non-T1 tasks unless strictly EXPIRING.
    if t1_only and task_tier != "T1" and lane_state != "EXPIRING":
        return False, math.inf, {"laneId": lane_id, "state": lane_state, "blocked": "T1-only model (not EXPIRING)"}

    # Non-T1 tasks never go to SCARCE lanes unless explicitly relaxed in fallback stage 1.
    if lane_state == "SCARCE" and task_tier != "T1" and not allow_scarce:
        return False, math.inf, {"laneId": lane_id, "state": lane_state, "blocked": "SCARCE lane reserved for T1 only"}

    # Orchestrator self-preservation.
    is_self = bool(orchestrator and prov == orchestrator)
    self_penalty = 0.0
    if is_self:
        weekly_res = float(settings.get("orchestrator_weekly_reserve_pct", 20.0))
        sess_res = float(settings.get("orchestrator_session_reserve_pct", 30.0))
        low_weekly = any(b.headroom_pct < weekly_res for b in weekly_buckets)
        low_sess = any(b.headroom_pct < sess_res for b in session_buckets)
        if lane_state in ("SCARCE", "CRITICAL") or low_weekly or low_sess:
            if not allow_critical:
                return False, math.inf, {
                    "laneId": lane_id,
                    "state": lane_state,
                    "blocked": "orchestrator self-preservation reserve",
                }
        self_penalty = 5.0 if lane_state == "EXPIRING" else 25.0

    # Tier gap & upshift logic.
    tier_gap = max(0, task_rank - lane_rank)
    soft_exp_hrs = float(settings.get("soft_expiring_hours_threshold", 72.0))
    soft_exp_head = float(settings.get("soft_expiring_min_headroom_pct", 45.0))
    is_soft_expiring = (
        not any_stale
        and lane_state == "SURPLUS"
        and binding.hours_left is not None
        and binding.hours_left <= soft_exp_hrs
        and binding.headroom_pct >= soft_exp_head
    )

    expiry_boost = 0.0
    upshifted = False
    if lane_state == "EXPIRING" and not any_stale:
        # Reward upgrading to a stronger model on an expiring bucket (model up, effort stays at task tier).
        quality_excess_penalty = -(tier_gap * 5.0)
        hrs = max(binding.hours_left or 1.0, 1.0)
        expiry_boost = binding.headroom_pct * min(1.0, 24.0 / hrs)
        if tier_gap > 0:
            upshifted = True
    elif is_soft_expiring:
        quality_excess_penalty = -(tier_gap * 2.0)
        expiry_boost = binding.headroom_pct * 0.25
        if tier_gap > 0:
            upshifted = True
    else:
        # Never upshift into ON-PACE / SCARCE / stale lanes.
        quality_excess_penalty = tier_gap * 22.0

    # Concurrency / anti-dogpile penalty.
    in_flight = snap.active_reservations_by_provider.get(prov, 0) + (
        extra_concurrency.get(prov, 0) if extra_concurrency else 0
    )
    max_conc = int(settings.get("max_concurrent_per_provider", 4))
    conc_penalty = in_flight * 12.0 + (35.0 if in_flight >= max_conc else 0.0)

    # Session pressure soft penalty + rolling 5h-window anchor awareness.
    session_penalty = 0.0
    anchor_penalty = 0.0
    for sb in session_buckets:
        if sb.effective_used_pct >= 50.0:
            session_penalty += (sb.effective_used_pct - 50.0) * 0.8
        # Avoid tripping an unstarted 5h rolling window for a single small T3/T4 task
        # when already-open windows have headroom.
        if (
            task_tier in ("T3", "T4")
            and batch_size == 1
            and sb.used_pct == 0.0
            and sb.resets_at is None
        ):
            anchor_penalty += 8.0

    # Prompt-cache warmth stickiness for sequential multi-round loops on non-SCARCE lanes.
    warm_bonus = 0.0
    if warm_lane_id and lane_id == warm_lane_id and lane_state not in ("SCARCE", "CRITICAL") and not any_stale:
        warm_bonus = 25.0

    stale_penalty = 15.0 if any_stale else 0.0
    pace_term = -(binding.slack_pct if binding.slack_pct is not None else 0.0)
    score = (
        STATE_BASE_SCORE[lane_state]
        + (0.6 * pace_term)
        + quality_excess_penalty
        + self_penalty
        + stale_penalty
        + conc_penalty
        + session_penalty
        + anchor_penalty
        - expiry_boost
        - warm_bonus
    )

    # Effort matches task tier (raise model on upshift, not effort).
    opts_map = lane.get("options_by_tier") or {}
    options = opts_map.get(task_tier) or opts_map.get(lane_tier) or []

    reason_parts = [f"state={lane_state}"]
    if binding.slack_pct is not None:
        reason_parts.append(f"slack={binding.slack_pct:+.1f}pp")
    if binding.hours_left is not None and binding.hours_left <= 72.0:
        reason_parts.append(f"resets_in={binding.hours_left:.1f}h")
    if upshifted:
        reason_parts.append(f"upshifted({task_tier}->{lane_tier})")
    if warm_bonus > 0:
        reason_parts.append("cache_warm")
    if anchor_penalty > 0:
        reason_parts.append("unstarted_5h_anchor")
    if is_self:
        reason_parts.append("self_penalized")
    if any_stale:
        reason_parts.append("stale_data")

    return True, round(score, 2), {
        "laneId": lane_id,
        "providerInstanceId": prov,
        "model": lane["model"],
        "lab": lane_lab,
        "laneTier": lane_tier,
        "taskTier": task_tier,
        "options": options,
        "state": lane_state,
        "upshifted": upshifted,
        "score": round(score, 2),
        "buckets": lane.get("buckets", []),
        "bindingBucket": binding.to_dict(),
        "reason": ", ".join(reason_parts),
    }


def _normalize_str_set(val: str | list[str] | None) -> set[str]:
    out: set[str] = set()
    if isinstance(val, str) and val.strip():
        out.add(val.strip())
    elif isinstance(val, list):
        out.update(str(x).strip() for x in val if str(x).strip())
    return out


def pick_routes(
    cfg: dict[str, Any],
    snap: QuotaSnapshot,
    task_tier: str,
    kind: str = "build",
    orchestrator: str | None = None,
    exclude_lab: str | None = None,
    exclude_lane: str | list[str] | None = None,
    exclude_providers: str | list[str] | None = None,
    allow_providers: str | list[str] | None = None,
    attempt: int = 1,
    affinity_key: str | None = None,
    count: int = 1,
    dry_run: bool = False,
    allow_critical: bool = False,
    record_ledger: bool = True,
) -> dict[str, Any]:
    raw_tier = task_tier.upper()
    if raw_tier not in TIER_RANK:
        raise ValueError(f"Unknown tier '{task_tier}'; expected one of T1, T2, T3, T4")
    attempt = max(1, int(attempt))
    tier = TIER_ESCALATE[raw_tier] if attempt >= 2 else raw_tier
    escalated = tier != raw_tier
    count = max(1, min(20, int(count)))

    excl_lanes = _normalize_str_set(exclude_lane)
    excl_provs = _normalize_str_set(exclude_providers)
    allow_provs = _normalize_str_set(allow_providers)

    warm_lane_id = snap.warm_affinity_lanes.get(affinity_key) if affinity_key else None

    settings = cfg.get("settings", {})
    ledger_path = expand_path(settings.get("ledger_path", "~/.config/t3-router/ledger.jsonl"))
    est_cost = float((settings.get("tier_cost_pct") or {}).get(tier, 0.5))

    picks: list[dict[str, Any]] = []
    extra_res: dict[tuple[str, str], float] = {}
    extra_conc: dict[str, int] = {}
    last_blocked: list[dict[str, Any]] = []

    for idx in range(count):
        candidates: list[tuple[float, dict[str, Any]]] = []
        blocked: list[dict[str, Any]] = []
        for lane in cfg.get("lanes", []):
            ok, sc, detail = _evaluate_lane(
                lane,
                snap,
                cfg,
                tier,
                kind,
                orchestrator,
                exclude_lab,
                count,
                allow_critical,
                exclude_lanes=excl_lanes,
                exclude_providers=excl_provs,
                allow_providers=allow_provs,
                warm_lane_id=warm_lane_id if idx == 0 else None,
                extra_reservations=extra_res,
                extra_concurrency=extra_conc,
            )
            if ok:
                candidates.append((sc, detail))
            else:
                blocked.append(detail)

        # Two-stage fallback when all primary candidates were gated:
        # Stage 1: relax SCARCE on non-self providers first (keep orchestrator self-preservation intact).
        if not candidates and not allow_critical:
            for lane in cfg.get("lanes", []):
                ok, sc, detail = _evaluate_lane(
                    lane,
                    snap,
                    cfg,
                    tier,
                    kind,
                    orchestrator,
                    exclude_lab,
                    count,
                    allow_critical=False,
                    allow_scarce=True,
                    exclude_lanes=excl_lanes,
                    exclude_providers=excl_provs,
                    allow_providers=allow_provs,
                    warm_lane_id=warm_lane_id if idx == 0 else None,
                    extra_reservations=extra_res,
                    extra_concurrency=extra_conc,
                )
                if ok:
                    detail["reason"] += ", fallback_scarce_other"
                    candidates.append((sc, detail))

        # Stage 2: only if literally no non-self non-critical provider exists, allow self/critical fallback.
        if not candidates and not allow_critical:
            for lane in cfg.get("lanes", []):
                ok, sc, detail = _evaluate_lane(
                    lane,
                    snap,
                    cfg,
                    tier,
                    kind,
                    None,
                    exclude_lab,
                    count,
                    allow_critical=True,
                    allow_scarce=True,
                    exclude_lanes=excl_lanes,
                    exclude_providers=excl_provs,
                    allow_providers=allow_provs,
                    warm_lane_id=warm_lane_id if idx == 0 else None,
                    extra_reservations=extra_res,
                    extra_concurrency=extra_conc,
                )
                if ok:
                    detail["reason"] += ", fallback_override"
                    candidates.append((sc, detail))

        candidates.sort(key=lambda item: (item[0], item[1]["laneId"]))
        last_blocked = blocked
        if not candidates:
            break

        _, chosen = candidates[0]
        if escalated:
            chosen["escalated"] = True
            chosen["requestedTier"] = raw_tier
            chosen["reason"] = f"escalated({raw_tier}->{tier}), " + chosen["reason"]
        else:
            chosen["escalated"] = False
        route_id = f"rt-{snap.captured_at.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        chosen["routeId"] = route_id
        chosen["alternatives"] = [
            {
                "laneId": c["laneId"],
                "providerInstanceId": c["providerInstanceId"],
                "model": c["model"],
                "state": c["state"],
                "score": c["score"],
            }
            for _, c in candidates[1:4]
        ]
        picks.append(chosen)

        # Spread subsequent items in the same batch across providers.
        prov = chosen["providerInstanceId"]
        extra_conc[prov] = extra_conc.get(prov, 0) + 1
        for pair in chosen["buckets"]:
            key = (str(pair[0]), str(pair[1]))
            extra_res[key] = extra_res.get(key, 0.0) + est_cost

        if record_ledger and not dry_run:
            append_ledger_entry(
                ledger_path,
                {
                    "event": "pick",
                    "ts": snap.captured_at.isoformat(),
                    "routeId": route_id,
                    "tier": tier,
                    "requestedTier": raw_tier,
                    "attempt": attempt,
                    "kind": kind,
                    "orchestrator": orchestrator,
                    "excludeLab": exclude_lab,
                    "excludeProviders": sorted(excl_provs) if excl_provs else None,
                    "allowProviders": sorted(allow_provs) if allow_provs else None,
                    "affinityKey": affinity_key,
                    "laneId": chosen["laneId"],
                    "providerInstanceId": prov,
                    "model": chosen["model"],
                    "options": chosen["options"],
                    "state": chosen["state"],
                    "upshifted": chosen["upshifted"],
                    "escalated": escalated,
                    "score": chosen["score"],
                    "estimatedCostPct": est_cost,
                    "buckets": chosen["buckets"],
                    "dryRun": False,
                },
            )

    return {
        "capturedAtUtc": snap.captured_at.isoformat(),
        "capturedAtPt": fmt_pt(snap.captured_at),
        "request": {
            "tier": raw_tier,
            "effectiveTier": tier,
            "attempt": attempt,
            "kind": kind,
            "orchestrator": orchestrator,
            "excludeLab": exclude_lab,
            "excludeLane": sorted(excl_lanes) if excl_lanes else None,
            "excludeProviders": sorted(excl_provs) if excl_provs else None,
            "allowProviders": sorted(allow_provs) if allow_provs else None,
            "affinityKey": affinity_key,
            "count": count,
            "dryRun": dry_run,
        },
        "picks": picks,
        "blockedCount": len(last_blocked),
        "blockedSample": last_blocked[:6],
    }


def recommend_orchestrator(cfg: dict[str, Any], snap: QuotaSnapshot) -> list[dict[str, Any]]:
    ranked: list[tuple[float, dict[str, Any]]] = []
    for lane in cfg.get("lanes", []):
        if not lane.get("orchestrator_eligible"):
            continue
        ok, sc, detail = _evaluate_lane(
            lane,
            snap,
            cfg,
            task_tier="T1",
            kind="orchestrate",
            orchestrator=None,
            exclude_lab=None,
            batch_size=1,
            allow_critical=False,
        )
        if ok:
            ranked.append((sc, detail))
    ranked.sort(key=lambda item: (item[0], item[1]["laneId"]))
    return [d for _, d in ranked]


def build_status_report(cfg: dict[str, Any], snap: QuotaSnapshot) -> dict[str, Any]:
    providers_out: list[dict[str, Any]] = []
    for prov_id, pmeta in cfg.get("providers", {}).items():
        buckets = [bs.to_dict() for (p, _), bs in sorted(snap.buckets.items()) if p == prov_id]
        primary_id = pmeta.get("primary_weekly_bucket")
        primary_bucket = next((b for b in buckets if b["bucketId"] == primary_id), None) if primary_id else None
        weekly_states = [b["state"] for b in buckets if b["kind"] != "session"]
        summary_state = (
            primary_bucket["state"]
            if primary_bucket is not None
            else (
                max(weekly_states, key=lambda s: STATE_ORDER[s])
                if weekly_states
                else ("ERROR" if prov_id in snap.provider_errors else "UNKNOWN")
            )
        )
        providers_out.append(
            {
                "providerInstanceId": prov_id,
                "displayName": pmeta.get("display_name", prov_id),
                "lab": pmeta.get("lab"),
                "summaryState": summary_state,
                "cacheAgeMinutes": round(snap.provider_ages_min[prov_id], 1)
                if snap.provider_ages_min.get(prov_id) is not None
                else None,
                "activeReservations": snap.active_reservations_by_provider.get(prov_id, 0),
                "error": snap.provider_errors.get(prov_id),
                "buckets": buckets,
            }
        )

    orch = recommend_orchestrator(cfg, snap)
    return {
        "capturedAtUtc": snap.captured_at.isoformat(),
        "capturedAtPt": fmt_pt(snap.captured_at),
        "recommendedOrchestrator": orch[0] if orch else None,
        "orchestratorRanking": [
            {
                "providerInstanceId": o["providerInstanceId"],
                "model": o["model"],
                "state": o["state"],
                "score": o["score"],
                "reason": o["reason"],
            }
            for o in orch[:4]
        ],
        "providers": providers_out,
        "creditAlerts": [a.to_dict() for a in snap.credit_alerts],
    }


def record_outcome(
    cfg: dict[str, Any],
    route_id: str,
    status: str,
    lane_id: str | None = None,
    notes: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    allowed = {"ok", "error", "failed", "timeout", "rework", "rejected"}
    st = status.lower().strip()
    if st not in allowed:
        raise ValueError(f"Invalid status '{status}'; expected one of {sorted(allowed)}")
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    ledger_path = expand_path(cfg.get("settings", {}).get("ledger_path", "~/.config/t3-router/ledger.jsonl"))
    resolved_lane = lane_id
    if not resolved_lane and route_id:
        for rec in reversed(read_ledger_entries(ledger_path, lookback_hours=48.0, now=now_dt)):
            if rec.get("event") == "pick" and rec.get("routeId") == route_id and rec.get("laneId"):
                resolved_lane = str(rec["laneId"])
                break
    entry = {
        "event": "outcome",
        "ts": now_dt.isoformat(),
        "routeId": route_id,
        "laneId": resolved_lane,
        "status": st,
        "notes": notes,
    }
    append_ledger_entry(ledger_path, entry)
    return entry


def format_status_human(report: dict[str, Any], compact: bool = False) -> str:
    lines: list[str] = []
    if compact:
        orch = report.get("recommendedOrchestrator")
        orch_str = (
            f"{orch['providerInstanceId']}/{orch['model']} ({orch['state']})"
            if orch
            else "none"
        )
        lines.append(f"[t3-router quota | {report['capturedAtPt']} | best orchestrator: {orch_str}]")
        parts: list[str] = []
        for p in report.get("providers", []):
            pid = p["providerInstanceId"]
            if p.get("error"):
                parts.append(f"{pid}:ERR")
                continue
            wb = [b for b in p.get("buckets", []) if b["kind"] != "session"]
            if not wb:
                continue
            b = next(
                (
                    x
                    for x in wb
                    if x["bucketId"] in ("primary", "seven_day", "gemini-weekly", "weekly", "subscription", "totalPercentUsed")
                ),
                wb[0],
            )
            hrs = f"/{b['hoursLeft']:.0f}h" if b.get("hoursLeft") is not None else ""
            extra = ""
            b3p = next((x for x in wb if x["bucketId"] == "3p-weekly"), None)
            if b3p is not None:
                extra = f"+3P:{b3p['usedPercent']:.0f}%"
            parts.append(f"{pid}:{b['usedPercent']:.0f}%({b['state']}{hrs}){extra}")
        lines.append("  " + " | ".join(parts))
        for alert in report.get("creditAlerts", []):
            if alert["recommendation"] == "REDEEM_WORTHWHILE" or (
                alert.get("hoursToExpiry") is not None and alert["hoursToExpiry"] <= 72.0
            ):
                lines.append(
                    f"  Credit alert: {alert['provider']} {alert['label']} "
                    f"(exp {alert['expiresAtPt']}, rebate={alert['currentRebatePct']:.0f}% -> {alert['recommendation']})"
                )
        return "\n".join(lines)

    lines.append(f"T3 Subscription Quota Board ({report['capturedAtPt']})")
    orch = report.get("recommendedOrchestrator")
    if orch:
        lines.append(
            f"Recommended top-level orchestrator: {orch['providerInstanceId']} / {orch['model']} "
            f"[{orch['state']}] ({orch['reason']})"
        )
    lines.append("")
    for p in report.get("providers", []):
        age = f"{p['cacheAgeMinutes']:.0f}m ago" if p["cacheAgeMinutes"] is not None else "n/a"
        err = f" ERROR: {p['error']}" if p.get("error") else ""
        lines.append(
            f"- {p['displayName']} ({p['providerInstanceId']}) [{p['summaryState']}] "
            f"cache={age} inflight={p['activeReservations']}{err}"
        )
        for b in p.get("buckets", []):
            slack_s = f"slack={b['slackPercent']:+.1f}pp" if b["slackPercent"] is not None else "slack=n/a"
            rst = f"resets {b['resetsAtPt']} ({b['hoursLeft']:.1f}h)" if b["resetsAtPt"] else "no active reset"
            res_s = f" +{b['reservedPercent']:.1f}%res" if b["reservedPercent"] > 0 else ""
            lines.append(
                f"    {b['label']:32s} {b['usedPercent']:5.1f}%{res_s} [{b['state']:8s}] {slack_s:14s} {rst}"
            )
    if report.get("creditAlerts"):
        lines.append("")
        lines.append("Reset Credit Alerts (kept outside automated score):")
        for a in report["creditAlerts"]:
            lines.append(
                f"  - {a['provider']}: {a['label']} (x{a['availableCount']}) exp {a['expiresAtPt']} "
                f"| current rebate ~{a['currentRebatePct']:.0f}% -> {a['recommendation']}"
            )
    return "\n".join(lines)
