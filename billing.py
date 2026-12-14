#!/usr/bin/env python3
"""API Billing, $300 GCP Credit Monitor, Budget Guard & Daily Report Engine.

Reads exact per-turn token usage from `data/token_usage.db` (`token_events`)
and calculates real-time USD / CNY / JPY costs per model, per chat, and per day.

Features:
1. Per-model Vertex AI / Gemini pricing (input, cached_input, output + thought).
2. Google Cloud $300 Welcome Credit tracker (with initial spent offset & expiry).
3. Configurable daily / monthly budget limits with 4 over-budget policies:
   - ``warn``: notify admin DM only
   - ``downgrade``: force cheaper model (e.g. ``gemini-3.8-flash``) for group chats
   - ``pause_group``: pause group chat messages at ws-guard (0 Token cost)
   - ``pause_all``: pause all non-admin messages at ws-guard (Admin DM stays online)
4. Scheduled daily billing summary DM + 80%/100% budget alerts to Admin QQ.

Pure Python standard library; cross-process safe via atomic JSON writes and
SQLite read-only WAL queries.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import sqlite3
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401
import token_usage  # noqa: E402
from file_lock import file_lock  # noqa: E402

BILLING_CONFIG_PATH = os.path.join(_SCRIPT_DIR, "data", "billing_config.json")
BILLING_STATE_PATH = os.path.join(_SCRIPT_DIR, "data", "billing_state.json")
BILLING_LOCK_PATH = os.path.join(_SCRIPT_DIR, "data", "billing.lock")

# Verified Vertex AI Global pricing (USD per 1M tokens) as of 2026-12:
# - gemini-4-carbon / argon: $4.00 input / $0.20 cached / $20.00 output (standard rate from 2026-12-01)
# - gemini-4-neon:           $3.00 input / $0.15 cached / $15.00 output
# - gemini-4-hydrogen:       $1.50 input / $0.075 cached / $7.50 output (+ thinking)
# - gemini-3.8-flash:        $0.75 input / $0.075 cached / $3.75 output (2026 intro rate through 2026-12-31;
#                            transitions to $1.50 / $7.50 standard rate starting 2027-01-01)
# - gemini-3.5-flash-lite:   $0.30 input / $0.03 cached / $2.50 output
DEFAULT_PRICING: Dict[str, Dict[str, float]] = {
    "gemini-4-carbon": {
        "input": 4.00,
        "cached_input": 0.20,
        "output": 20.00,
    },
    "gemini-4-argon": {
        "input": 4.00,
        "cached_input": 0.20,
        "output": 20.00,
    },
    "gemini-4-neon": {
        "input": 3.00,
        "cached_input": 0.15,
        "output": 15.00,
    },
    "gemini-4-hydrogen": {
        "input": 1.50,
        "cached_input": 0.075,
        "output": 7.50,
    },
    "gemini-3.8-flash": {
        "input": 0.75,
        "cached_input": 0.075,
        "output": 3.75,
    },
    "gemini-3.5-flash-lite": {
        "input": 0.30,
        "cached_input": 0.03,
        "output": 2.50,
    },
    "gemini-2.5-pro": {
        "input": 1.25,
        "cached_input": 0.125,
        "output": 10.00,
    },
    "gemini-2.5-flash": {
        "input": 0.30,
        "cached_input": 0.03,
        "output": 2.50,
    },
    "default": {
        "input": 1.50,
        "cached_input": 0.075,
        "output": 7.50,
    },
}

_GEMINI_38_FLASH_2027_STANDARD = {
    "input": 1.50,
    "cached_input": 0.15,
    "output": 7.50,
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "credit_total_usd": 300.0,
    "credit_initial_spent_usd": 0.0,
    "credit_expires_at": "",
    "usd_to_cny": 7.25,
    "usd_to_jpy": 158.2,
    "daily_budget_usd": 0.0,
    "monthly_budget_usd": 0.0,
    "total_budget_usd": 0.0,
    "over_budget_action": "downgrade",  # warn | downgrade | pause_group | pause_all
    "downgrade_model": "gemini-3.8-flash",
    "tier2_budget_pct": 200,
    "tier2_downgrade_model": "gemini-3.5-flash-lite",
    "alert_threshold_pct": 80,
    "daily_report_enabled": True,
    "daily_report_hour": 21,
    "daily_report_minute": 0,
    "pricing": copy.deepcopy(DEFAULT_PRICING),
}

VALID_ACTIONS = ("warn", "downgrade", "pause_group", "pause_all", "switch_agy")

ACTION_LABELS = {
    "warn": "仅提醒管理员",
    "downgrade": "自动降级省钱模型",
    "pause_group": "暂停群聊（私聊保留）",
    "pause_all": "暂停全部非管理员会话",
    "switch_agy": "自动切换 Antigravity CLI (agy)",
}

_CFG_LOCK = threading.Lock()
_CFG_CACHE: Dict[str, Any] = {"mtime": -1.0, "data": None}

_GUARD_LOCK = threading.Lock()
_GUARD_CACHE: Dict[str, Any] = {"ts": 0.0, "today_usd": 0.0, "month_usd": 0.0, "all_time_usd": 0.0}
_GUARD_CACHE_TTL = 15.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_float(val: Any, default: float = 0.0, min_v: float = 0.0, max_v: float = 1e9) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        n = float(val)
        if n != n:  # NaN
            return default
        return max(min_v, min(max_v, n))
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0, min_v: int = 0, max_v: int = 100000) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        n = int(float(val))
        return max(min_v, min(max_v, n))
    except (TypeError, ValueError):
        return default


def _normalize_pricing(raw: Any) -> Dict[str, Dict[str, float]]:
    merged = copy.deepcopy(DEFAULT_PRICING)
    if isinstance(raw, dict):
        for k, v in raw.items():
            name = str(k or "").strip()
            if not name or not isinstance(v, dict):
                continue
            base = merged.get(name) or merged["default"]
            merged[name] = {
                "input": round(_safe_float(v.get("input"), base["input"], 0.0, 1000.0), 6),
                "cached_input": round(_safe_float(v.get("cached_input"), base["cached_input"], 0.0, 1000.0), 6),
                "output": round(_safe_float(v.get("output"), base["output"], 0.0, 1000.0), 6),
            }
    return merged


def _normalize_config(raw: Any) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["credit_total_usd"] = round(_safe_float(src.get("credit_total_usd"), cfg["credit_total_usd"], 0.0, 1000000.0), 4)
    cfg["credit_initial_spent_usd"] = round(
        _safe_float(src.get("credit_initial_spent_usd"), cfg["credit_initial_spent_usd"], 0.0, 1000000.0), 4
    )
    exp = str(src.get("credit_expires_at") if "credit_expires_at" in src else cfg["credit_expires_at"]).strip()
    cfg["credit_expires_at"] = exp[:16]
    cfg["usd_to_cny"] = round(_safe_float(src.get("usd_to_cny"), cfg["usd_to_cny"], 0.1, 100.0), 4)
    cfg["usd_to_jpy"] = round(_safe_float(src.get("usd_to_jpy"), cfg["usd_to_jpy"], 1.0, 10000.0), 4)
    cfg["daily_budget_usd"] = round(_safe_float(src.get("daily_budget_usd"), cfg["daily_budget_usd"], 0.0, 100000.0), 4)
    cfg["monthly_budget_usd"] = round(_safe_float(src.get("monthly_budget_usd"), cfg["monthly_budget_usd"], 0.0, 100000.0), 4)
    cfg["total_budget_usd"] = round(_safe_float(src.get("total_budget_usd"), cfg["total_budget_usd"], 0.0, 1000000.0), 4)
    act = str(src.get("over_budget_action") or cfg["over_budget_action"]).strip().lower()
    cfg["over_budget_action"] = act if act in VALID_ACTIONS else "downgrade"
    dm = str(src.get("downgrade_model") or cfg["downgrade_model"]).strip()
    cfg["downgrade_model"] = dm or "gemini-3.8-flash"
    cfg["tier2_budget_pct"] = _safe_int(src.get("tier2_budget_pct"), cfg["tier2_budget_pct"], 0, 10000)
    t2m = str(src.get("tier2_downgrade_model") or cfg["tier2_downgrade_model"]).strip()
    cfg["tier2_downgrade_model"] = t2m or "gemini-3.5-flash-lite"
    cfg["alert_threshold_pct"] = _safe_int(src.get("alert_threshold_pct"), cfg["alert_threshold_pct"], 0, 100)
    if "daily_report_enabled" in src:
        cfg["daily_report_enabled"] = bool(src.get("daily_report_enabled"))
    cfg["daily_report_hour"] = _safe_int(src.get("daily_report_hour"), cfg["daily_report_hour"], 0, 23)
    cfg["daily_report_minute"] = _safe_int(src.get("daily_report_minute"), cfg["daily_report_minute"], 0, 59)
    cfg["pricing"] = _normalize_pricing(src.get("pricing"))
    return cfg


def load_config(force: bool = False) -> Dict[str, Any]:
    """Load `data/billing_config.json` with mtime cache; create defaults if absent."""
    with _CFG_LOCK:
        try:
            mtime = os.path.getmtime(BILLING_CONFIG_PATH)
        except OSError:
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            try:
                os.makedirs(os.path.dirname(BILLING_CONFIG_PATH), exist_ok=True)
                bot_env.atomic_write_text(
                    BILLING_CONFIG_PATH,
                    json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                )
                mtime = os.path.getmtime(BILLING_CONFIG_PATH)
            except Exception:
                mtime = -1.0
            _CFG_CACHE["mtime"] = mtime
            _CFG_CACHE["data"] = cfg
            return copy.deepcopy(cfg)

        if not force and _CFG_CACHE["data"] is not None and mtime == _CFG_CACHE["mtime"]:
            return copy.deepcopy(_CFG_CACHE["data"])

        try:
            with open(BILLING_CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
        except Exception:
            raw = {}
        cfg = _normalize_config(raw)
        _CFG_CACHE["mtime"] = mtime
        _CFG_CACHE["data"] = cfg
        return copy.deepcopy(cfg)


def save_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge `patch` into `data/billing_config.json` and return normalized config."""
    os.makedirs(os.path.dirname(BILLING_CONFIG_PATH), exist_ok=True)
    with file_lock(BILLING_LOCK_PATH):
        cur = load_config(force=True)
        merged = dict(cur)
        if isinstance(patch, dict):
            for k, v in patch.items():
                if k == "pricing" and isinstance(v, dict):
                    p = copy.deepcopy(merged.get("pricing") or DEFAULT_PRICING)
                    for mk, mv in v.items():
                        if isinstance(mv, dict):
                            p[str(mk).strip()] = mv
                    merged["pricing"] = p
                else:
                    merged[k] = v
        normalized = _normalize_config(merged)
        bot_env.atomic_write_text(
            BILLING_CONFIG_PATH,
            json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
        )
        with _CFG_LOCK:
            try:
                _CFG_CACHE["mtime"] = os.path.getmtime(BILLING_CONFIG_PATH)
            except OSError:
                _CFG_CACHE["mtime"] = -1.0
            _CFG_CACHE["data"] = copy.deepcopy(normalized)
    # Invalidate guard cache so new limits take effect immediately
    with _GUARD_LOCK:
        _GUARD_CACHE["ts"] = 0.0
    return normalized


def _load_state() -> Dict[str, Any]:
    try:
        with open(BILLING_STATE_PATH, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {"last_daily_report_date": "", "last_daily_report_ts": 0, "alerts_sent": {}}


def _save_state(state: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(BILLING_STATE_PATH), exist_ok=True)
    bot_env.atomic_write_text(
        BILLING_STATE_PATH,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


# ---------------------------------------------------------------------------
# Pricing & Cost Calculation
# ---------------------------------------------------------------------------

def _is_subscription_backend(model: str = "", backend: str = "") -> bool:
    """Return True when a token event came from Antigravity CLI (`agy`) subscription (not Vertex API)."""
    b = str(backend or "").strip().lower()
    if b in ("agy", "antigravity", "acp", "cli"):
        return True
    m = str(model or "").strip().lower()
    return m.startswith("agy:")


def _has_backend_col(conn: sqlite3.Connection) -> bool:
    try:
        cols = {
            str(r[1]).lower()
            for r in conn.execute("PRAGMA table_info(token_events)").fetchall()
        }
        return "backend" in cols
    except Exception:
        return False


def resolve_model_pricing(
    model: str,
    pricing_table: Optional[Dict[str, Dict[str, float]]] = None,
    day_key: str = "",
) -> Dict[str, float]:
    table = pricing_table or load_config().get("pricing") or DEFAULT_PRICING
    m = str(model or "").strip().lower()
    if m.startswith("models/"):
        m = m[7:]
    if m.startswith("agy:"):
        return {"input": 0.0, "cached_input": 0.0, "output": 0.0}

    rates = None
    if m in table:
        rates = table[m]
    else:
        # Prefix / substring matching for versioned aliases (e.g. gemini-3.8-flash-001)
        for k, v in table.items():
            if k == "default":
                continue
            kl = k.lower()
            if m and (m.startswith(kl) or kl in m):
                rates = v
                break
    if rates is None:
        if "flash-lite" in m or "lite" in m:
            rates = table.get("gemini-3.5-flash-lite") or table.get("gemini-2.5-flash") or table["default"]
        elif "flash" in m:
            rates = table.get("gemini-3.8-flash") or table.get("gemini-2.5-flash") or table["default"]
        elif "carbon" in m:
            rates = table.get("gemini-4-carbon") or DEFAULT_PRICING["gemini-4-carbon"]
        elif "argon" in m:
            rates = table.get("gemini-4-argon") or DEFAULT_PRICING["gemini-4-argon"]
        elif "neon" in m:
            rates = table.get("gemini-4-neon") or DEFAULT_PRICING["gemini-4-neon"]
        elif "hydrogen" in m or "gemini-4" in m:
            rates = table.get("gemini-4-hydrogen") or table["default"]
        else:
            rates = table.get("default") or DEFAULT_PRICING["default"]

    # Gemini 3.8 Flash Vertex AI introductory pricing ($0.75 / $3.75) ends 2026-12-31;
    # starting 2027-01-01 apply standard pricing ($1.50 / $7.50) unless user customized the rate.
    if (
        "3.8-flash" in m
        and day_key
        and str(day_key)[:10] >= "2027-01-01"
        and abs(float(rates.get("input", 0)) - 0.75) < 1e-6
        and abs(float(rates.get("output", 0)) - 3.75) < 1e-6
    ):
        return dict(_GEMINI_38_FLASH_2027_STANDARD)

    return rates


def calculate_cost_usd(
    model: str,
    input_tokens: int = 0,
    cached_read_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
    total_tokens: int = 0,
    precision: str = "exact",
    pricing_table: Optional[Dict[str, Dict[str, float]]] = None,
    backend: str = "",
    day_key: str = "",
) -> float:
    """Compute USD cost for a token event (or aggregated model totals).

    Antigravity CLI (`backend='agy'`) uses the user's Google AI Pro/Ultra subscription
    rather than Vertex AI per-token billing, so its API USD cost is $0.00.
    Vertex AI Gemini bills thinking/reasoning tokens at the output token rate.
    For imprecise log-backfill events lacking split breakdown, conservatively
    estimates 85% input / 15% output.
    """
    if _is_subscription_backend(model, backend):
        return 0.0
    rates = resolve_model_pricing(model, pricing_table, day_key=day_key)
    inp = max(0, int(input_tokens or 0))
    cached = max(0, int(cached_read_tokens or 0))
    out = max(0, int(output_tokens or 0))
    thought = max(0, int(thought_tokens or 0))
    tot = max(0, int(total_tokens or 0))

    if inp == 0 and cached == 0 and out == 0 and thought == 0 and tot > 0:
        inp = int(tot * 0.85)
        out = max(0, tot - inp)

    billable_out = out + thought
    usd = (
        inp * rates["input"]
        + cached * rates["cached_input"]
        + billable_out * rates["output"]
    ) / 1_000_000.0
    return max(0.0, usd)


def format_usd(usd: float) -> str:
    val = float(usd or 0.0)
    if val == 0:
        return "$0.00"
    if val < 0.01:
        return f"${val:.4f}"
    if val < 1.0:
        return f"${val:.3f}"
    return f"${val:,.2f}"


def format_cny(cny: float) -> str:
    val = float(cny or 0.0)
    if val == 0:
        return "¥0.00"
    if val < 0.01:
        return f"¥{val:.4f}"
    if val < 1.0:
        return f"¥{val:.3f}"
    return f"¥{val:,.2f}"


def _format_tokens(n: int) -> str:
    val = int(n or 0)
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}K"
    return str(val)


# ---------------------------------------------------------------------------
# SQLite Ledger Queries
# ---------------------------------------------------------------------------

def _open_token_db(db_path: Optional[str] = None) -> Optional[sqlite3.Connection]:
    path = token_usage._resolve_db_path(db_path)
    if not os.path.isfile(path):
        return None
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def _range_start_ts(range_key: str, now_ts: Optional[float] = None) -> float:
    now = now_ts if now_ts is not None else time.time()
    rk = str(range_key or "24h").strip().lower()
    if rk == "today":
        dt = datetime.datetime.fromtimestamp(now)
        return datetime.datetime(dt.year, dt.month, dt.day).timestamp()
    if rk == "24h":
        return now - 86400.0
    if rk == "7d":
        return now - 7 * 86400.0
    if rk == "30d":
        return now - 30 * 86400.0
    if rk == "month":
        dt = datetime.datetime.fromtimestamp(now)
        return datetime.datetime(dt.year, dt.month, 1).timestamp()
    return 0.0


def _aggregate_cost_for_where(
    conn: sqlite3.Connection,
    where_sql: str,
    params: tuple,
    pricing: Dict[str, Dict[str, float]],
) -> Dict[str, Any]:
    has_be = _has_backend_col(conn)
    be_sel = "backend" if has_be else "'' AS backend"
    be_grp = ", backend" if has_be else ""
    rows = conn.execute(
        f"""
        SELECT
            day_key,
            model,
            precision,
            {be_sel},
            COUNT(*) AS calls,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(cached_read_tokens), 0) AS cached_read_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(thought_tokens), 0) AS thought_tokens,
            COALESCE(SUM(total_tokens), 0) AS total_tokens
        FROM token_events
        WHERE {where_sql}
        GROUP BY day_key, model, precision{be_grp}
        """,
        params,
    ).fetchall()

    usd = 0.0
    calls = inp = cached = out = thought = tot = 0
    for r in rows:
        c = int(r["calls"] or 0)
        i = int(r["input_tokens"] or 0)
        ca = int(r["cached_read_tokens"] or 0)
        o = int(r["output_tokens"] or 0)
        th = int(r["thought_tokens"] or 0)
        t = int(r["total_tokens"] or 0)
        usd += calculate_cost_usd(
            r["model"] or "",
            input_tokens=i,
            cached_read_tokens=ca,
            output_tokens=o,
            thought_tokens=th,
            total_tokens=t,
            precision=r["precision"] or "exact",
            pricing_table=pricing,
            backend=r["backend"] or "",
            day_key=r["day_key"] or "",
        )
        calls += c
        inp += i
        cached += ca
        out += o
        thought += th
        tot += t

    return {
        "usd": round(usd, 6),
        "calls": calls,
        "input_tokens": inp,
        "cached_read_tokens": cached,
        "output_tokens": out,
        "thought_tokens": thought,
        "total_tokens": tot,
    }


def _format_duration_cn(secs: int) -> str:
    s = max(0, int(secs or 0))
    if s <= 0:
        return "即将释放"
    h = s // 3600
    m = (s % 3600) // 60
    if h > 0 and m > 0:
        return f"{h} 小时 {m} 分后"
    if h > 0:
        return f"{h} 小时后"
    return f"{max(1, m)} 分钟后"


def _compute_agy_quota_stats(
    conn: Optional[sqlite3.Connection],
    now: float,
    today_key: str,
) -> Dict[str, Any]:
    """Compute exact local Antigravity CLI (`agy`) 5-hour rolling window and 7-day weekly usage."""
    empty_win = {
        "calls": 0,
        "input_tokens": 0,
        "cached_read_tokens": 0,
        "output_tokens": 0,
        "thought_tokens": 0,
        "total_tokens": 0,
        "by_model": [],
    }
    w5 = dict(empty_win, oldest_ts=0, next_release_secs=0, next_release_label="当前 5h 窗口空闲")
    w7 = dict(empty_win, avg_daily_calls=0.0, avg_daily_tokens=0)
    today_agy = {"calls": 0, "total_tokens": 0}

    if conn is not None:
        has_be = _has_backend_col(conn)
        agy_where = "(backend IN ('agy', 'antigravity', 'acp', 'cli') OR LOWER(model) LIKE 'agy:%')" if has_be else "LOWER(model) LIKE 'agy:%'"

        def _query_window(since_ts: float) -> tuple[Dict[str, Any], float]:
            rows = conn.execute(
                f"""
                SELECT
                    COALESCE(NULLIF(TRIM(model), ''), 'unknown') AS model,
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_read_tokens), 0) AS cached_read_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(thought_tokens), 0) AS thought_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    MIN(ts) AS min_ts
                FROM token_events
                WHERE ts >= ? AND {agy_where}
                GROUP BY model
                ORDER BY total_tokens DESC, calls DESC
                """,
                (since_ts,),
            ).fetchall()
            acc = {
                "calls": 0,
                "input_tokens": 0,
                "cached_read_tokens": 0,
                "output_tokens": 0,
                "thought_tokens": 0,
                "total_tokens": 0,
                "by_model": [],
            }
            oldest = 0.0
            for r in rows:
                c = int(r["calls"] or 0)
                i = int(r["input_tokens"] or 0)
                ca = int(r["cached_read_tokens"] or 0)
                o = int(r["output_tokens"] or 0)
                th = int(r["thought_tokens"] or 0)
                t = int(r["total_tokens"] or 0)
                mts = float(r["min_ts"] or 0.0)
                if mts > 0 and (oldest <= 0 or mts < oldest):
                    oldest = mts
                acc["calls"] += c
                acc["input_tokens"] += i
                acc["cached_read_tokens"] += ca
                acc["output_tokens"] += o
                acc["thought_tokens"] += th
                acc["total_tokens"] += t
                acc["by_model"].append({
                    "model": str(r["model"] or "unknown"),
                    "calls": c,
                    "total_tokens": t,
                })
            return acc, oldest

        win5_data, oldest_5h = _query_window(now - 5 * 3600.0)
        w5.update(win5_data)
        if oldest_5h > 0 and w5["calls"] > 0:
            rel = max(0, int(round((oldest_5h + 5 * 3600.0) - now)))
            w5["oldest_ts"] = int(oldest_5h)
            w5["next_release_secs"] = rel
            w5["next_release_label"] = f"最早记录将于 {_format_duration_cn(rel)}滚出 5h 窗口"

        win7_data, oldest_7d = _query_window(now - 7 * 86400.0)
        w7.update(win7_data)
        if w7["calls"] > 0:
            span_days = max(1.0, min(7.0, (now - (oldest_7d or now)) / 86400.0))
            w7["avg_daily_calls"] = round(w7["calls"] / span_days, 1)
            w7["avg_daily_tokens"] = int(round(w7["total_tokens"] / span_days))

        trow = conn.execute(
            f"SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS total_tokens FROM token_events WHERE day_key = ? AND {agy_where}",
            (today_key,),
        ).fetchone()
        if trow:
            today_agy["calls"] = int(trow["calls"] or 0)
            today_agy["total_tokens"] = int(trow["total_tokens"] or 0)

    return {
        "window_5h": w5,
        "window_7d": w7,
        "today": today_agy,
        "official_quota_api_available": False,
        "note": "基于本机 agy 实际调用统计（Antigravity 官方 CLI 暂未开放查询云端 5h / 周剩余百分比接口）",
    }


def _enrich_currency(bucket: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    usd = float(bucket.get("usd") or 0.0)
    out = dict(bucket)
    out["usd"] = round(usd, 6)
    out["cny"] = round(usd * float(cfg["usd_to_cny"]), 4)
    out["jpy"] = round(usd * float(cfg["usd_to_jpy"]), 2)
    return out


def _resolve_chat_name(
    session_key: str,
    chat_type: str,
    group_id: str,
    group_map: Optional[Dict[str, str]] = None,
    user_meta: Optional[Dict[str, Any]] = None,
    mem_names: Optional[Dict[str, str]] = None,
) -> tuple[str, str]:
    target_id = group_id
    if chat_type == "group":
        name = (group_map or {}).get(group_id) or (f"群 {group_id}" if group_id else session_key)
        return name, target_id
    if chat_type == "dm":
        uid = session_key.split(":")[-1] if ":" in session_key else ""
        target_id = uid
        meta = (user_meta or {}).get(session_key) or {}
        name = (
            (meta.get("name") if isinstance(meta, dict) else "")
            or (mem_names or {}).get(uid)
            or (f"QQ {uid}" if uid else session_key)
        )
        return name, target_id
    if session_key == "system:memory_sleep":
        return "夜间记忆整理", ""
    return session_key, ""


def get_billing_summary(
    range_key: str = "24h",
    group_map: Optional[Dict[str, str]] = None,
    user_meta: Optional[Dict[str, Any]] = None,
    mem_names: Optional[Dict[str, str]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Build complete billing & budget analytics payload for WebUI and QQ reports."""
    cfg = load_config()
    state = _load_state()
    pricing = cfg["pricing"]

    now = time.time()
    dt_now = datetime.datetime.fromtimestamp(now)
    today_key = dt_now.strftime("%Y-%m-%d")
    yesterday_key = (dt_now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    month_prefix = dt_now.strftime("%Y-%m-")
    start_ts = _range_start_ts(range_key, now)

    empty_bucket = {
        "usd": 0.0,
        "cny": 0.0,
        "jpy": 0.0,
        "calls": 0,
        "input_tokens": 0,
        "cached_read_tokens": 0,
        "output_tokens": 0,
        "thought_tokens": 0,
        "total_tokens": 0,
    }
    today_b = dict(empty_bucket)
    yesterday_b = dict(empty_bucket)
    month_b = dict(empty_bucket)
    all_b = dict(empty_bucket)
    range_b = dict(empty_bucket)
    by_model: List[Dict[str, Any]] = []
    by_chat: List[Dict[str, Any]] = []
    by_day: List[Dict[str, Any]] = []
    avg_7d_usd = 0.0

    conn = _open_token_db(db_path)
    if conn is not None:
        try:
            today_b = _enrich_currency(_aggregate_cost_for_where(conn, "day_key = ?", (today_key,), pricing), cfg)
            yesterday_b = _enrich_currency(_aggregate_cost_for_where(conn, "day_key = ?", (yesterday_key,), pricing), cfg)
            month_b = _enrich_currency(_aggregate_cost_for_where(conn, "day_key LIKE ?", (f"{month_prefix}%",), pricing), cfg)
            all_b = _enrich_currency(_aggregate_cost_for_where(conn, "1=1", (), pricing), cfg)
            range_b = _enrich_currency(
                _aggregate_cost_for_where(conn, "ts >= ?", (start_ts,), pricing), cfg
            )

            # 7d average for remaining-days estimation
            b7 = _aggregate_cost_for_where(conn, "ts >= ?", (now - 7 * 86400.0,), pricing)
            first_row = conn.execute("SELECT MIN(ts) AS min_ts FROM token_events").fetchone()
            min_ts = float(first_row["min_ts"] or now) if first_row else now
            active_days = max(1.0, min(7.0, (now - min_ts) / 86400.0))
            avg_7d_usd = float(b7["usd"]) / active_days

            has_be = _has_backend_col(conn)
            be_sel = "backend" if has_be else "'' AS backend"
            be_grp = ", backend" if has_be else ""

            # By model (in selected range)
            m_rows = conn.execute(
                f"""
                SELECT
                    day_key,
                    COALESCE(NULLIF(TRIM(model), ''), 'unknown') AS model,
                    precision,
                    {be_sel},
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_read_tokens), 0) AS cached_read_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(thought_tokens), 0) AS thought_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM token_events
                WHERE ts >= ?
                GROUP BY day_key, model, precision{be_grp}
                """,
                (start_ts,),
            ).fetchall()
            m_acc: Dict[str, Dict[str, Any]] = {}
            for r in m_rows:
                raw_mname = str(r["model"] or "unknown")
                be = str(r["backend"] or "").strip().lower()
                dk = str(r["day_key"] or "")
                is_sub = _is_subscription_backend(raw_mname, be)
                display_mname = f"{raw_mname} (agy 订阅)" if (is_sub and not raw_mname.endswith("(agy 订阅)")) else raw_mname
                item = m_acc.setdefault(
                    display_mname,
                    {
                        "model": display_mname,
                        "backend": "agy" if is_sub else (be or "gemini_api"),
                        "calls": 0,
                        "input_tokens": 0,
                        "cached_read_tokens": 0,
                        "output_tokens": 0,
                        "thought_tokens": 0,
                        "total_tokens": 0,
                        "usd": 0.0,
                        "pricing": {"input": 0.0, "cached_input": 0.0, "output": 0.0}
                        if is_sub
                        else resolve_model_pricing(raw_mname, pricing, day_key=dk),
                    },
                )
                i = int(r["input_tokens"] or 0)
                ca = int(r["cached_read_tokens"] or 0)
                o = int(r["output_tokens"] or 0)
                th = int(r["thought_tokens"] or 0)
                t = int(r["total_tokens"] or 0)
                item["calls"] += int(r["calls"] or 0)
                item["input_tokens"] += i
                item["cached_read_tokens"] += ca
                item["output_tokens"] += o
                item["thought_tokens"] += th
                item["total_tokens"] += t
                item["usd"] += calculate_cost_usd(
                    raw_mname, i, ca, o, th, t, r["precision"] or "exact", pricing, backend=be, day_key=dk
                )
            total_range_usd = float(range_b["usd"])
            for item in m_acc.values():
                item["usd"] = round(item["usd"], 6)
                item["cny"] = round(item["usd"] * float(cfg["usd_to_cny"]), 4)
                item["share_pct"] = round((item["usd"] / total_range_usd * 100.0) if total_range_usd > 0 else 0.0, 1)
                by_model.append(item)
            by_model.sort(key=lambda x: (-x["usd"], -x["total_tokens"]))

            # By chat (in selected range)
            c_rows = conn.execute(
                f"""
                SELECT
                    day_key,
                    session_key,
                    chat_type,
                    group_id,
                    model,
                    precision,
                    {be_sel},
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_read_tokens), 0) AS cached_read_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(thought_tokens), 0) AS thought_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM token_events
                WHERE ts >= ?
                GROUP BY day_key, session_key, chat_type, group_id, model, precision{be_grp}
                """,
                (start_ts,),
            ).fetchall()
            c_acc: Dict[str, Dict[str, Any]] = {}
            for r in c_rows:
                skey = str(r["session_key"] or "")
                ctype = str(r["chat_type"] or "group")
                gid = str(r["group_id"] or "")
                item = c_acc.get(skey)
                if item is None:
                    cname, tid = _resolve_chat_name(skey, ctype, gid, group_map, user_meta, mem_names)
                    item = {
                        "session_key": skey,
                        "chat_type": ctype,
                        "target_id": tid,
                        "name": cname,
                        "calls": 0,
                        "total_tokens": 0,
                        "usd": 0.0,
                    }
                    c_acc[skey] = item
                i = int(r["input_tokens"] or 0)
                ca = int(r["cached_read_tokens"] or 0)
                o = int(r["output_tokens"] or 0)
                th = int(r["thought_tokens"] or 0)
                t = int(r["total_tokens"] or 0)
                item["calls"] += int(r["calls"] or 0)
                item["total_tokens"] += t
                item["usd"] += calculate_cost_usd(
                    r["model"] or "",
                    i,
                    ca,
                    o,
                    th,
                    t,
                    r["precision"] or "exact",
                    pricing,
                    backend=r["backend"] or "",
                    day_key=r["day_key"] or "",
                )
            for item in c_acc.values():
                item["usd"] = round(item["usd"], 6)
                item["cny"] = round(item["usd"] * float(cfg["usd_to_cny"]), 4)
                item["share_pct"] = round((item["usd"] / total_range_usd * 100.0) if total_range_usd > 0 else 0.0, 1)
                by_chat.append(item)
            by_chat.sort(key=lambda x: (-x["usd"], -x["total_tokens"]))

            # By day (last 14 days)
            since_14d = (dt_now - datetime.timedelta(days=13)).strftime("%Y-%m-%d")
            d_rows = conn.execute(
                f"""
                SELECT
                    day_key,
                    model,
                    precision,
                    {be_sel},
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cached_read_tokens), 0) AS cached_read_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(thought_tokens), 0) AS thought_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM token_events
                WHERE day_key >= ?
                GROUP BY day_key, model, precision{be_grp}
                ORDER BY day_key ASC
                """,
                (since_14d,),
            ).fetchall()
            d_acc: Dict[str, Dict[str, Any]] = {}
            for offset in range(13, -1, -1):
                dk = (dt_now - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
                d_acc[dk] = {"day": dk, "calls": 0, "total_tokens": 0, "usd": 0.0, "cny": 0.0}
            for r in d_rows:
                dk = str(r["day_key"] or "")
                if dk not in d_acc:
                    d_acc[dk] = {"day": dk, "calls": 0, "total_tokens": 0, "usd": 0.0, "cny": 0.0}
                item = d_acc[dk]
                i = int(r["input_tokens"] or 0)
                ca = int(r["cached_read_tokens"] or 0)
                o = int(r["output_tokens"] or 0)
                th = int(r["thought_tokens"] or 0)
                t = int(r["total_tokens"] or 0)
                item["calls"] += int(r["calls"] or 0)
                item["total_tokens"] += t
                item["usd"] += calculate_cost_usd(
                    r["model"] or "",
                    i,
                    ca,
                    o,
                    th,
                    t,
                    r["precision"] or "exact",
                    pricing,
                    backend=r["backend"] or "",
                    day_key=dk,
                )
            for dk in sorted(d_acc.keys()):
                it = d_acc[dk]
                it["usd"] = round(it["usd"], 6)
                it["cny"] = round(it["usd"] * float(cfg["usd_to_cny"]), 4)
                by_day.append(it)

            agy_quota = _compute_agy_quota_stats(conn, now, today_key)
        finally:
            conn.close()
    else:
        agy_quota = _compute_agy_quota_stats(None, now, today_key)

    # Credit remaining calculations
    credit_total = float(cfg["credit_total_usd"])
    init_spent = float(cfg["credit_initial_spent_usd"])
    bot_spent = float(all_b["usd"])
    total_spent = init_spent + bot_spent
    remaining_usd = max(0.0, credit_total - total_spent)
    used_pct = round(min(100.0, (total_spent / credit_total * 100.0)) if credit_total > 0 else 0.0, 2)

    days_left: Optional[int] = None
    exp_str = str(cfg.get("credit_expires_at") or "").strip()
    if exp_str:
        try:
            exp_dt = datetime.datetime.strptime(exp_str[:10], "%Y-%m-%d").date()
            days_left = (exp_dt - dt_now.date()).days
        except ValueError:
            days_left = None

    est_days_remaining: Optional[int] = None
    if avg_7d_usd > 0.0001:
        est_days_remaining = int(min(99999, remaining_usd / avg_7d_usd))

    credit_info = {
        "total_usd": round(credit_total, 2),
        "initial_spent_usd": round(init_spent, 4),
        "bot_spent_usd": round(bot_spent, 6),
        "total_spent_usd": round(total_spent, 6),
        "total_spent_cny": round(total_spent * float(cfg["usd_to_cny"]), 4),
        "remaining_usd": round(remaining_usd, 4),
        "remaining_cny": round(remaining_usd * float(cfg["usd_to_cny"]), 2),
        "remaining_jpy": round(remaining_usd * float(cfg["usd_to_jpy"]), 0),
        "used_pct": used_pct,
        "expires_at": exp_str,
        "days_left": days_left,
        "avg_daily_usd_7d": round(avg_7d_usd, 6),
        "est_days_remaining": est_days_remaining,
    }

    # Budget evaluation (supports daily, monthly, and cumulative total limits + Tier 2)
    daily_cap = float(cfg["daily_budget_usd"])
    monthly_cap = float(cfg["monthly_budget_usd"])
    total_cap = float(cfg.get("total_budget_usd") or 0.0)
    daily_pct = round((float(today_b["usd"]) / daily_cap * 100.0), 1) if daily_cap > 0 else 0.0
    monthly_pct = round((float(month_b["usd"]) / monthly_cap * 100.0), 1) if monthly_cap > 0 else 0.0
    total_pct = round((float(total_spent) / total_cap * 100.0), 1) if total_cap > 0 else 0.0
    max_pct = max(daily_pct, monthly_pct, total_pct)
    over_daily = daily_cap > 0 and float(today_b["usd"]) >= daily_cap
    over_monthly = monthly_cap > 0 and float(month_b["usd"]) >= monthly_cap
    over_total = total_cap > 0 and float(total_spent) >= total_cap
    is_over = over_daily or over_monthly or over_total
    tier2_pct = int(cfg.get("tier2_budget_pct") or 0)
    is_tier2 = is_over and tier2_pct > 0 and max_pct >= tier2_pct
    over_action = str(cfg["over_budget_action"])

    switch_limit = cumulative_switch_limit(cfg) if over_action == "switch_agy" else 0
    budget_info = {
        "switch_limit_usd": switch_limit,
        "switch_remaining_usd": round(max(0, switch_limit - total_spent), 4) if switch_limit else None,
        "daily_budget_usd": daily_cap,
        "daily_budget_cny": round(daily_cap * float(cfg["usd_to_cny"]), 2),
        "monthly_budget_usd": monthly_cap,
        "monthly_budget_cny": round(monthly_cap * float(cfg["usd_to_cny"]), 2),
        "total_budget_usd": total_cap,
        "total_budget_cny": round(total_cap * float(cfg["usd_to_cny"]), 2),
        "daily_used_pct": daily_pct,
        "monthly_used_pct": monthly_pct,
        "total_used_pct": total_pct,
        "over_daily": over_daily,
        "over_monthly": over_monthly,
        "over_total": over_total,
        "is_over_budget": is_over,
        "is_tier2": is_tier2,
        "tier": 2 if is_tier2 else (1 if is_over else 0),
        "tier2_budget_pct": tier2_pct,
        "tier2_downgrade_model": cfg["tier2_downgrade_model"],
        "over_budget_action": over_action,
        "over_budget_action_label": ACTION_LABELS.get(over_action, over_action),
        "active_action": over_action if is_over else "none",
        "downgrade_model": cfg["downgrade_model"],
    }

    return {
        "range_key": range_key,
        "today_key": today_key,
        "today": today_b,
        "yesterday": yesterday_b,
        "month": month_b,
        "all_time": all_b,
        "range": range_b,
        "credit": credit_info,
        "budget": budget_info,
        "by_model": by_model,
        "by_chat": by_chat,
        "chat_costs": {c["session_key"]: {"usd": c["usd"], "cny": c["cny"], "share_pct": c["share_pct"]} for c in by_chat},
        "by_day": by_day,
        "report_state": {
            "last_daily_report_date": state.get("last_daily_report_date", ""),
            "last_daily_report_ts": state.get("last_daily_report_ts", 0),
        },
        "backend": get_backend_info(),
        "agy_quota": agy_quota,
        "config": cfg,
    }


# ---------------------------------------------------------------------------
# Fast Budget Guard (called on hot path by ws-guard and gemini_acp_backend)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# LLM Backend Status & Auto-Failover to Antigravity CLI (`agy`)
# ---------------------------------------------------------------------------

def _current_backend_mode() -> tuple[str, str]:
    """Return `(effective_mode, raw_env_setting)` where effective_mode is 'gemini_api' or 'agy'.

    Always prioritizes the latest `LLM_BACKEND` on disk (`bot.env`) so cross-process switches
    (from WebUI or ws-guard) are reflected immediately instead of being masked by stale process env.
    """
    raw = ""
    try:
        if os.path.isfile(bot_env.ENV_FILE):
            with open(bot_env.ENV_FILE, "r", encoding="utf-8-sig") as fh:
                for ln in fh:
                    item = bot_env._parse_line(ln)
                    if item and item[0] == "LLM_BACKEND":
                        raw = str(item[1] or "").strip().lower()
    except OSError:
        pass
    if not raw:
        raw = str(os.environ.get("LLM_BACKEND") or "auto").strip().lower()

    if raw in ("agy", "antigravity", "acp", "cli"):
        return "agy", raw
    if raw in ("gemini_api", "gemini", "api", "vertex"):
        return "gemini_api", raw

    try:
        import gemini_api_client as _gac
        eff = "gemini_api" if _gac.has_any_credentials() else "agy"
    except Exception:
        eff = "gemini_api"
    return eff, raw or "auto"


def get_backend_info() -> Dict[str, Any]:
    """Return live model backend status and local `agy` CLI availability."""
    eff, raw = _current_backend_mode()
    agy_ok, agy_path, agy_reason = bot_env.check_agy_cli_available()
    state = _load_state()
    last_sw = state.get("last_backend_switch") if isinstance(state.get("last_backend_switch"), dict) else {}
    return {
        "backend": eff,
        "raw_setting": raw,
        "is_using_agy": eff == "agy",
        "backend_label": "Antigravity CLI (agy)" if eff == "agy" else "Gemini API (Vertex / AI Studio)",
        "agy_available": agy_ok,
        "agy_path": agy_path,
        "agy_reason": agy_reason,
        "last_switch_at": int(last_sw.get("ts") or 0),
        "last_switch_from": str(last_sw.get("from") or ""),
        "last_switch_to": str(last_sw.get("to") or ""),
        "last_switch_reason": str(last_sw.get("reason") or ""),
    }


def _trigger_bot_restart_async() -> None:
    """Restart cc-connect + ws-guard cleanly via WebUI control API (fallback to bot_runner.py)."""
    def _do():
        try:
            import urllib.request
            port = str(os.environ.get("WEBUI_PORT") or "8765").strip() or "8765"
            url = f"http://127.0.0.1:{port}/api/control/restart-bot"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                url,
                data=b"{}",
                headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
                method="POST",
            )
            with opener.open(req, timeout=25) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        try:
            import subprocess
            py = bot_env.resolve_python_bin(_SCRIPT_DIR)
            subprocess.Popen(
                [py, os.path.join(_SCRIPT_DIR, "bot_runner.py"), "restart"],
                cwd=_SCRIPT_DIR,
                env=bot_env.build_subprocess_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **bot_env.hidden_popen_kwargs(detached=True),
            )
        except Exception:
            pass

    threading.Thread(target=_do, daemon=True).start()


def switch_llm_backend(
    target: str,
    *,
    reason: str = "",
    napcat_call: Optional[Callable[..., Any]] = None,
    trigger_restart: bool = True,
    allow_missing_agy: bool = False,
) -> Dict[str, Any]:
    """Switch `LLM_BACKEND` in `bot.env` between `'agy'` and `'gemini_api'`, optionally restarting the bot."""
    norm = str(target or "").strip().lower()
    if norm in ("agy", "antigravity", "acp", "cli"):
        norm = "agy"
    elif norm in ("gemini_api", "gemini", "api", "vertex"):
        norm = "gemini_api"
    else:
        return {"ok": False, "switched": False, "error": f"不支持的后端类型：{target}"}

    cur_eff, _ = _current_backend_mode()
    agy_ok, agy_path, agy_reason = bot_env.check_agy_cli_available()
    if norm == "agy" and not agy_ok and not allow_missing_agy:
        return {
            "ok": False,
            "switched": False,
            "backend": cur_eff,
            "agy_available": False,
            "agy_path": agy_path,
            "error": agy_reason,
        }

    already = cur_eff == norm
    now = int(time.time())
    with file_lock(BILLING_LOCK_PATH):
        bot_env.upsert_env_key("LLM_BACKEND", norm)
        state = _load_state()
        state.pop("auto_switch_attempt_ts", None)
        if norm == "gemini_api":
            state.pop("vertex_spend_cap", None)
        state["last_backend_switch"] = {
            "ts": now,
            "from": cur_eff,
            "to": norm,
            "reason": str(reason or "手动切换")[:200],
        }
        _save_state(state)

    with _GUARD_LOCK:
        _GUARD_CACHE["ts"] = 0.0

    label = "Antigravity CLI (agy)" if norm == "agy" else "Gemini API (Vertex / AI Studio)"
    if napcat_call is not None:
        note = f"原因：{reason}\n" if reason else ""
        msg = (
            f"🔄 模型来源已切换为【{label}】（LLM_BACKEND={norm}）。\n"
            f"{note}"
            + ("机器人正在自动重启以生效，约 5 秒后恢复服务。" if trigger_restart else "重启机器人后生效。")
        )
        try:
            send_admin_billing_dm(napcat_call, msg)
        except Exception:
            pass

    if trigger_restart and not already:
        _trigger_bot_restart_async()
    elif trigger_restart and already:
        # Still restart when explicitly requested via WebUI / manual switch to guarantee clean state
        _trigger_bot_restart_async()

    return {
        "ok": True,
        "switched": not already,
        "already": already,
        "backend": norm,
        "backend_label": label,
        "agy_available": agy_ok,
        "agy_path": agy_path,
        "restarting": bool(trigger_restart),
        "reason": str(reason or ""),
    }


def _get_spend_usd_cached(db_path: Optional[str] = None) -> tuple[float, float, float]:
    now = time.time()
    # A different ACP process can record usage while a message waits in the queue.
    path = token_usage._resolve_db_path(db_path)
    def stamp(filename):
        try:
            st = os.stat(filename)
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None
    fingerprint = (path, stamp(path), stamp(str(path) + "-wal"), stamp(BILLING_CONFIG_PATH),
                   datetime.date.today())
    with _GUARD_LOCK:
        if (_GUARD_CACHE.get("fingerprint") == fingerprint and
                0 <= now - float(_GUARD_CACHE.get("ts") or 0.0) < _GUARD_CACHE_TTL):
            return (
                float(_GUARD_CACHE["today_usd"]),
                float(_GUARD_CACHE["month_usd"]),
                float(_GUARD_CACHE.get("all_time_usd") or 0.0),
            )

    cfg = load_config()
    pricing = cfg["pricing"]
    dt_now = datetime.datetime.fromtimestamp(now)
    today_key = dt_now.strftime("%Y-%m-%d")
    month_prefix = dt_now.strftime("%Y-%m-")
    today_usd = 0.0
    month_usd = 0.0
    all_time_usd = 0.0

    conn = _open_token_db(db_path)
    if conn is not None:
        try:
            today_usd = float(_aggregate_cost_for_where(conn, "day_key = ?", (today_key,), pricing)["usd"])
            month_usd = float(_aggregate_cost_for_where(conn, "day_key LIKE ?", (f"{month_prefix}%",), pricing)["usd"])
            all_time_usd = float(_aggregate_cost_for_where(conn, "1=1", (), pricing)["usd"])
        except Exception:
            pass
        finally:
            conn.close()

    with _GUARD_LOCK:
        _GUARD_CACHE["fingerprint"] = fingerprint
        _GUARD_CACHE["ts"] = now
        _GUARD_CACHE["today_usd"] = today_usd
        _GUARD_CACHE["month_usd"] = month_usd
        _GUARD_CACHE["all_time_usd"] = all_time_usd
    return today_usd, month_usd, all_time_usd


def _get_today_month_usd_cached(db_path: Optional[str] = None) -> tuple[float, float]:
    t, m, _ = _get_spend_usd_cached(db_path=db_path)
    return t, m


def cumulative_switch_limit(cfg):
    """The first positive credit/total limit wins. Both use the same spend counter."""
    limits = (float(cfg.get(k) or 0) for k in ("credit_total_usd", "total_budget_usd"))
    return min((amount for amount in limits if amount > 0), default=0.0)


def _credit_stop_reason(cfg, spent):
    cap = float(cfg.get("credit_total_usd") or 0)
    if cap > 0 and spent >= cap:
        return f"本地估算累计花费 {format_usd(spent)} 已达赠金上限 {format_usd(cap)}"
    expiry = str(cfg.get("credit_expires_at") or "").strip()
    if cap > 0 and expiry:
        try:
            if datetime.date.today() >= datetime.date.fromisoformat(expiry):
                return f"已到配置的赠金截止日 {expiry}"
        except ValueError:
            pass
    return str(_load_state().get("vertex_spend_cap") or "")


def record_vertex_spend_cap(code, error):
    """Only a provider HTTP response may latch a spend cap, never generated text."""
    import bot_plugins
    if (code != 403 or "spend cap breached" not in str(error).lower()
            or not bot_plugins.is_enabled("billing_guard")
            or load_config()["over_budget_action"] != "switch_agy"):
        return False
    with file_lock(BILLING_LOCK_PATH):
        if _current_backend_mode()[0] == "agy":
            return False
        state = _load_state()
        state["vertex_spend_cap"] = "Vertex AI 返回支出上限错误 (HTTP 403)"
        _save_state(state)
    return True


def api_switch_pending():
    """Stop new paid calls, including background work, until the scheduler switches."""
    import bot_plugins
    mode, raw = _current_backend_mode()
    if mode == "agy" and raw != "auto":
        return True  # Old API workers can outlive the bot.env update.
    if load_config()["over_budget_action"] != "switch_agy" or not bot_plugins.is_enabled("billing_guard"):
        return False
    return evaluate_budget_guard(is_admin=False, is_group=False)["should_pause"]


def evaluate_budget_guard(
    is_admin: bool = False,
    is_group: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate active budget guard policy for an incoming message or model turn.

    Admin DMs are NEVER paused so the owner can always manage or adjust limits.
    """
    cfg = load_config()
    daily_cap = float(cfg["daily_budget_usd"])
    monthly_cap = float(cfg["monthly_budget_usd"])
    total_cap = float(cfg.get("total_budget_usd") or 0.0)
    action = str(cfg["over_budget_action"])
    cur_backend, _ = _current_backend_mode()

    # Already running on Antigravity CLI subscription (`agy`): no Vertex API spend -> never block/downgrade.
    if cur_backend == "agy":
        return {
            "over_budget": False,
            "tier": 0,
            "action": "none",
            "should_pause": False,
            "force_model": "",
            "reason": "",
            "today_usd": 0.0,
            "month_usd": 0.0,
            "total_usd": 0.0,
        }

    check_credit_cap = action == "switch_agy"
    if daily_cap <= 0 and monthly_cap <= 0 and total_cap <= 0 and not check_credit_cap:
        return {
            "over_budget": False,
            "tier": 0,
            "action": "none",
            "should_pause": False,
            "force_model": "",
            "reason": "",
            "today_usd": 0.0,
            "month_usd": 0.0,
            "total_usd": 0.0,
        }

    today_usd, month_usd, all_time_usd = _get_spend_usd_cached(db_path=db_path)
    total_usd = float(cfg.get("credit_initial_spent_usd") or 0.0) + all_time_usd
    daily_pct = (today_usd / daily_cap * 100.0) if daily_cap > 0 else 0.0
    monthly_pct = (month_usd / monthly_cap * 100.0) if monthly_cap > 0 else 0.0
    total_pct = (total_usd / total_cap * 100.0) if total_cap > 0 else 0.0
    max_pct = max(daily_pct, monthly_pct, total_pct)
    over_daily = daily_cap > 0 and today_usd >= daily_cap
    over_monthly = monthly_cap > 0 and month_usd >= monthly_cap
    over_total = total_cap > 0 and total_usd >= total_cap
    over_credit = _credit_stop_reason(cfg, total_usd) if check_credit_cap else ""

    if not over_daily and not over_monthly and not over_total and not over_credit:
        return {
            "over_budget": False,
            "tier": 0,
            "action": "none",
            "should_pause": False,
            "force_model": "",
            "reason": "",
            "today_usd": today_usd,
            "month_usd": month_usd,
            "total_usd": total_usd,
        }

    tier2_pct = int(cfg.get("tier2_budget_pct") or 0)
    tier = 2 if (tier2_pct > 0 and max_pct >= tier2_pct) else 1

    reasons = []
    if over_daily:
        reasons.append(f"今日花费 {format_usd(today_usd)} 已达日上限 {format_usd(daily_cap)} ({daily_pct:.0f}%)")
    if over_monthly:
        reasons.append(f"本月花费 {format_usd(month_usd)} 已达月上限 {format_usd(monthly_cap)} ({monthly_pct:.0f}%)")
    if over_total:
        reasons.append(f"累计花费 {format_usd(total_usd)} 已达总上限 {format_usd(total_cap)} ({total_pct:.0f}%)")
    if over_credit:
        reasons.append(over_credit)
    reason = "；".join(reasons)

    should_pause = False
    force_model = ""

    if not is_admin:
        if action == "switch_agy":
            # While still on gemini_api (e.g., agy CLI missing or restart pending), pause to prevent overspend.
            should_pause = True
        elif action == "pause_group" and is_group:
            should_pause = True
        elif action == "pause_all":
            should_pause = True
        elif action == "downgrade":
            if tier >= 2:
                force_model = str(cfg.get("tier2_downgrade_model") or "gemini-3.5-flash-lite").strip()
            else:
                force_model = str(cfg.get("downgrade_model") or "gemini-3.8-flash").strip()
        elif action == "warn" and tier >= 2:
            # Even in warn mode, hitting Tier 2 (>=200%) drops to Flash-Lite if configured
            force_model = str(cfg.get("tier2_downgrade_model") or "gemini-3.5-flash-lite").strip()

    return {
        "over_budget": True,
        "tier": tier,
        "action": action,
        "should_pause": should_pause,
        "force_model": force_model,
        "reason": reason,
        "today_usd": today_usd,
        "month_usd": month_usd,
        "total_usd": total_usd,
    }


# ---------------------------------------------------------------------------
# QQ Text Reports & Scheduled Daily Report / Alerts
# ---------------------------------------------------------------------------

def format_qq_billing_report(
    kind: str = "summary",
    group_map: Optional[Dict[str, str]] = None,
    db_path: Optional[str] = None,
) -> str:
    """Format a clean, readable Chinese billing report for QQ Admin DM."""
    rng = "today" if kind == "summary" else "7d"
    data = get_billing_summary(range_key=rng, group_map=group_map, db_path=db_path)
    today = data["today"]
    yest = data["yesterday"]
    month = data["month"]
    credit = data["credit"]
    budget = data["budget"]
    cfg = data["config"]

    lines: List[str] = []
    if kind == "daily":
        lines.append(f"📊 哈基米 API 每日账单日报（{data['today_key']}）")
    else:
        lines.append(f"📊 哈基米 API 实时账单（{data['today_key']}）")

    lines.append(
        f"• 今日花费：{format_usd(today['usd'])}（约 {format_cny(today['cny'])}）"
        f"｜{today['calls']} 次调用 / {_format_tokens(today['total_tokens'])} tok"
    )
    lines.append(
        f"• 昨日花费：{format_usd(yest['usd'])}（约 {format_cny(yest['cny'])}）"
        f"｜{yest['calls']} 次调用"
    )
    lines.append(
        f"• 本月累计：{format_usd(month['usd'])}（约 {format_cny(month['cny'])}）"
        f"｜{month['calls']} 次调用"
    )

    exp_part = ""
    if credit["expires_at"]:
        exp_part = f"，{credit['expires_at']} 到期"
        if credit["days_left"] is not None:
            exp_part += f"（剩 {credit['days_left']} 天）"
    if budget.get("switch_limit_usd"):
        lines.append(f"• 距累计切换上限还剩约 {format_usd(budget['switch_remaining_usd'])}"
                     f"（上限 {format_usd(budget['switch_limit_usd'])}{exp_part}）")
    else:
        lines.append(
            f"• 试用金估算余额：{format_usd(credit['remaining_usd'])} / {format_usd(credit['total_usd'])}"
            f"（约 {format_cny(credit['remaining_cny'])}，已用 {credit['used_pct']:.1f}%{exp_part}）"
        )

    # Budget line
    b_parts = []
    if budget["daily_budget_usd"] > 0:
        b_parts.append(f"日上限 {format_usd(budget['daily_budget_usd'])}（已用 {budget['daily_used_pct']:.1f}%）")
    if budget["monthly_budget_usd"] > 0:
        b_parts.append(f"月上限 {format_usd(budget['monthly_budget_usd'])}（已用 {budget['monthly_used_pct']:.1f}%）")
    if budget.get("total_budget_usd", 0) > 0:
        b_parts.append(f"总上限 {format_usd(budget['total_budget_usd'])}（已用 {budget['total_used_pct']:.1f}%）")
    if b_parts:
        if budget.get("is_tier2"):
            status_tag = f"🔴 已超 {budget['tier2_budget_pct']}% · 降智至 {budget['tier2_downgrade_model']}"
        elif budget["is_over_budget"]:
            status_tag = f"⚠️ 已触发【{budget['over_budget_action_label']}】"
        else:
            status_tag = "正常"
        lines.append(f"• 预算控制：{' / '.join(b_parts)}｜状态：{status_tag}")
    else:
        lines.append(f"• 预算控制：未设上限（私聊发 /总预算 280 可设总上限）")

    # Top models (today or 7d)
    if data["by_model"]:
        label = "今日模型明细" if rng == "today" else "近 7 天模型明细"
        m_items = [
            f"{m['model']} {format_usd(m['usd'])} ({m['calls']}次)"
            for m in data["by_model"][:3]
        ]
        lines.append(f"• {label}：" + "；".join(m_items))

    # Top chats
    if data["by_chat"]:
        label = "今日开销 TOP" if rng == "today" else "近 7 天开销 TOP"
        c_items = [
            f"{c['name']} {format_usd(c['usd'])}"
            for c in data["by_chat"][:3]
        ]
        lines.append(f"• {label}：" + "、".join(c_items))

    backend_info = data.get("backend") or get_backend_info()
    agy_tag = "已就绪" if backend_info.get("agy_available") else "未安装"
    lines.append(f"• 当前模型来源：{backend_info.get('backend_label')}（本地 agy CLI：{agy_tag}）")

    if kind == "summary":
        lines.append("💡 指令：/账单｜/总预算 280｜/后端｜/切换agy｜/切换api｜WebUI「用量与计费」可细调")
    return "\n".join(lines)


def _get_admin_qq_list() -> List[str]:
    raw = os.environ.get("ADMIN_QQ_IDS", "")
    return [x.strip() for x in raw.split(",") if x.strip().isdigit()]


def _fetch_group_map_via_napcat(napcat_call: Callable[..., Any]) -> Dict[str, str]:
    try:
        ok, data, _ = napcat_call("/get_group_list", {}, timeout=4.0)
        if ok and isinstance(data, list):
            out = {}
            for g in data:
                if isinstance(g, dict) and g.get("group_id") is not None:
                    out[str(g["group_id"])] = str(g.get("group_name") or "").strip() or f"群 {g['group_id']}"
            return out
    except Exception:
        pass
    return {}


def send_admin_billing_dm(
    napcat_call: Callable[..., Any],
    text: str,
    admin_qqs: Optional[List[str]] = None,
) -> Dict[str, Any]:
    targets = admin_qqs if admin_qqs is not None else _get_admin_qq_list()
    if not targets:
        return {"ok": False, "sent": 0, "error": "未配置 ADMIN_QQ_IDS"}
    sent = 0
    errors: List[str] = []
    for uid in targets:
        try:
            raw_res = napcat_call(
                "/send_private_msg",
                {"user_id": int(uid), "message": text},
                timeout=6.0,
            )
            if isinstance(raw_res, tuple) and len(raw_res) >= 3:
                ok, err = bool(raw_res[0]), str(raw_res[2] or "")
            elif isinstance(raw_res, tuple) and len(raw_res) == 2:
                ok, err = bool(raw_res[0]), ""
            else:
                ok, err = bool(raw_res is not None), ""
            if ok:
                sent += 1
            else:
                errors.append(f"{uid}: {err or 'failed'}")
        except Exception as exc:
            errors.append(f"{uid}: {exc}")
    return {"ok": sent > 0, "sent": sent, "errors": errors}


def send_manual_report(napcat_call: Callable[..., Any], kind: str = "daily") -> Dict[str, Any]:
    gmap = _fetch_group_map_via_napcat(napcat_call)
    text = format_qq_billing_report(kind=kind, group_map=gmap)
    res = send_admin_billing_dm(napcat_call, text)
    res["preview"] = text
    return res


def check_and_run_scheduled_tasks(napcat_call: Callable[..., Any]) -> Dict[str, Any]:
    """Run periodic budget threshold alerts and scheduled daily report (called by ws-guard)."""
    try:
        import bot_plugins
        if not bot_plugins.is_enabled("billing_guard"):
            return {"actions": []}
    except Exception:
        pass
    cfg = load_config()
    now = time.time()
    dt_now = datetime.datetime.fromtimestamp(now)
    today_key = dt_now.strftime("%Y-%m-%d")
    month_key = dt_now.strftime("%Y-%m")
    actions_taken: List[str] = []

    pending_switch_reason = ""
    cur_backend, _ = _current_backend_mode()

    with file_lock(BILLING_LOCK_PATH):
        state = _load_state()
        alerts_sent = state.get("alerts_sent") if isinstance(state.get("alerts_sent"), dict) else {}
        state_dirty = False

        # 1. Budget threshold alerts (80%, 100%, and Tier-2 e.g. 200%) — only while spending API credits
        daily_cap = float(cfg["daily_budget_usd"])
        monthly_cap = float(cfg["monthly_budget_usd"])
        total_cap = float(cfg.get("total_budget_usd") or 0.0)
        warn_pct = int(cfg.get("alert_threshold_pct") or 80)
        tier2_pct = int(cfg.get("tier2_budget_pct") or 0)
        tier2_model = str(cfg.get("tier2_downgrade_model") or "gemini-3.5-flash-lite")

        if cur_backend != "agy" and (daily_cap > 0 or monthly_cap > 0 or total_cap > 0):
            today_usd, month_usd, all_time_usd = _get_spend_usd_cached()
            total_usd = float(cfg.get("credit_initial_spent_usd") or 0.0) + all_time_usd
            alert_msgs: List[str] = []
            delivered_markers = {}

            if daily_cap > 0:
                dpct = today_usd / daily_cap * 100.0
                if tier2_pct > 0 and dpct >= tier2_pct and alerts_sent.get("daily_200") != today_key:
                    alert_msgs.append(
                        f"🔴 哈基米 API 二级降智触发：今日花费 {format_usd(today_usd)}（约 {format_cny(today_usd * cfg['usd_to_cny'])}）"
                        f"已达日预算 {format_usd(daily_cap)} 的 {dpct:.0f}%（≥{tier2_pct}%），群聊已自动降智切换为 {tier2_model}！"
                    )
                    delivered_markers["daily_200"] = today_key
                    delivered_markers["daily_100"] = today_key
                    delivered_markers["daily_80"] = today_key
                elif dpct >= 100.0 and alerts_sent.get("daily_100") != today_key:
                    alert_msgs.append(
                        f"🚨 哈基米 API 预算告警：今日花费 {format_usd(today_usd)}（约 {format_cny(today_usd * cfg['usd_to_cny'])}）"
                        f"已达日上限 {format_usd(daily_cap)}！当前策略：{ACTION_LABELS.get(cfg['over_budget_action'], cfg['over_budget_action'])}。"
                    )
                    delivered_markers["daily_100"] = today_key
                    delivered_markers["daily_80"] = today_key
                elif warn_pct > 0 and dpct >= warn_pct and alerts_sent.get("daily_80") != today_key:
                    alert_msgs.append(
                        f"⚠️ 哈基米 API 预算提醒：今日花费 {format_usd(today_usd)} 已达日上限 {format_usd(daily_cap)} 的 {dpct:.0f}%。"
                    )
                    delivered_markers["daily_80"] = today_key

            if monthly_cap > 0:
                mpct = month_usd / monthly_cap * 100.0
                if tier2_pct > 0 and mpct >= tier2_pct and alerts_sent.get("monthly_200") != month_key:
                    alert_msgs.append(
                        f"🔴 哈基米 API 月预算二级降智触发：本月花费 {format_usd(month_usd)}（约 {format_cny(month_usd * cfg['usd_to_cny'])}）"
                        f"已达月预算 {format_usd(monthly_cap)} 的 {mpct:.0f}%（≥{tier2_pct}%），群聊已自动降智切换为 {tier2_model}！"
                    )
                    delivered_markers["monthly_200"] = month_key
                    delivered_markers["monthly_100"] = month_key
                    delivered_markers["monthly_80"] = month_key
                elif mpct >= 100.0 and alerts_sent.get("monthly_100") != month_key:
                    alert_msgs.append(
                        f"🚨 哈基米 API 月预算告警：本月花费 {format_usd(month_usd)}（约 {format_cny(month_usd * cfg['usd_to_cny'])}）"
                        f"已达月上限 {format_usd(monthly_cap)}！当前策略：{ACTION_LABELS.get(cfg['over_budget_action'], cfg['over_budget_action'])}。"
                    )
                    delivered_markers["monthly_100"] = month_key
                    delivered_markers["monthly_80"] = month_key
                elif warn_pct > 0 and mpct >= warn_pct and alerts_sent.get("monthly_80") != month_key:
                    alert_msgs.append(
                        f"⚠️ 哈基米 API 月预算提醒：本月花费 {format_usd(month_usd)} 已达月上限 {format_usd(monthly_cap)} 的 {mpct:.0f}%。"
                    )
                    delivered_markers["monthly_80"] = month_key

            if total_cap > 0:
                tpct = total_usd / total_cap * 100.0
                total_key = f"{total_cap:.2f}"
                if tier2_pct > 0 and tpct >= tier2_pct and alerts_sent.get("total_200") != total_key:
                    alert_msgs.append(
                        f"🔴 哈基米 API 总预算二级触发：累计花费 {format_usd(total_usd)}（约 {format_cny(total_usd * cfg['usd_to_cny'])}）"
                        f"已达总上限 {format_usd(total_cap)} 的 {tpct:.0f}%（≥{tier2_pct}%），群聊已切换为 {tier2_model}！"
                    )
                    delivered_markers["total_200"] = total_key
                    delivered_markers["total_100"] = total_key
                    delivered_markers["total_80"] = total_key
                elif tpct >= 100.0 and alerts_sent.get("total_100") != total_key:
                    alert_msgs.append(
                        f"🚨 哈基米 API 总预算告警：累计花费 {format_usd(total_usd)}（约 {format_cny(total_usd * cfg['usd_to_cny'])}）"
                        f"已达总上限 {format_usd(total_cap)}！当前策略：{ACTION_LABELS.get(cfg['over_budget_action'], cfg['over_budget_action'])}。"
                    )
                    delivered_markers["total_100"] = total_key
                    delivered_markers["total_80"] = total_key
                elif warn_pct > 0 and tpct >= warn_pct and alerts_sent.get("total_80") != total_key:
                    alert_msgs.append(
                        f"⚠️ 哈基米 API 总预算提醒：累计花费 {format_usd(total_usd)} 已达总上限 {format_usd(total_cap)} 的 {tpct:.0f}%。"
                    )
                    delivered_markers["total_80"] = total_key

            if alert_msgs:
                res = send_admin_billing_dm(napcat_call, "\n".join(alert_msgs))
                if res.get("ok"):
                    alerts_sent.update(delivered_markers)
                    state_dirty = True
                    actions_taken.append("budget_alert")

        # 1b. Decide whether to auto-switch to Antigravity CLI (`agy`) when $300 credit or budget cap is reached.
        # IMPORTANT: execute switch_llm_backend() AFTER releasing BILLING_LOCK_PATH to avoid self-deadlock!
        if str(cfg.get("over_budget_action")) == "switch_agy" and cur_backend != "agy":
            today_usd, month_usd, all_time_usd = _get_spend_usd_cached()
            total_usd = float(cfg.get("credit_initial_spent_usd") or 0.0) + all_time_usd
            hit_reason = _credit_stop_reason(cfg, total_usd)
            if not hit_reason:
                for amount, cap, label in ((total_usd, total_cap, "总"), (today_usd, daily_cap, "日"),
                                           (month_usd, monthly_cap, "月")):
                    if cap > 0 and amount >= cap:
                        hit_reason = f"{label}预算已达上限 {format_usd(cap)}"
                        break
            # Reserve across processes, but allow a manual switch back to API to
            # be checked again on the same day. Successful switches clear the lease.
            last_attempt = float(state.get("auto_switch_attempt_ts") or 0)
            if hit_reason and not (last_attempt and 0 <= now - last_attempt < 300):
                state["auto_switch_attempt_ts"] = now
                state_dirty = True
                pending_switch_reason = hit_reason

        # 2. Scheduled daily report
        if bool(cfg.get("daily_report_enabled")):
            target_h = int(cfg.get("daily_report_hour", 21))
            target_m = int(cfg.get("daily_report_minute", 0))
            reached = (dt_now.hour, dt_now.minute) >= (target_h, target_m)
            if reached and state.get("last_daily_report_date") != today_key:
                gmap = _fetch_group_map_via_napcat(napcat_call)
                text = format_qq_billing_report(kind="daily", group_map=gmap)
                res = send_admin_billing_dm(napcat_call, text)
                if res.get("ok"):
                    state["last_daily_report_date"] = today_key
                    state["last_daily_report_ts"] = int(now)
                    state_dirty = True
                    actions_taken.append("daily_report")

        if state_dirty:
            state["alerts_sent"] = alerts_sent
            _save_state(state)

    if pending_switch_reason:
        sw_res = switch_llm_backend(
            "agy",
            reason=pending_switch_reason,
            napcat_call=napcat_call,
            trigger_restart=True,
        )
        if sw_res.get("ok"):
            actions_taken.append("auto_switch_agy")
        else:
            send_admin_billing_dm(
                napcat_call,
                f"⚠️ {pending_switch_reason}，尝试自动切换 Antigravity CLI (agy) 失败：{sw_res.get('error')}\n"
                "• 已暂停新的 API 请求，5 分钟后自动重试切换，安装并登录 agy CLI 后发 /切换agy 即可无缝续跑。",
            )
            actions_taken.append("auto_switch_agy_failed")

    return {"actions": actions_taken}
