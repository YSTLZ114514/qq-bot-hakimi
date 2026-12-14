#!/usr/bin/env python3
"""Local OneBot v11 WebSocket Guard Proxy between cc-connect and NapCat.

Solves cc-connect v1.5.3 busy-queue deadlock & group spam when `require_mention = false`:
1. Per-group in-flight gate: ensures at most 1 message per group is active in
   cc-connect at a time, completely preventing `message queued for busy session`
   and the resulting 15s `send_group_msg` readLoop deadlock!
2. Outbound spam blocker: strips/acks cc-connect's hardcoded busy notice
   ("📬 消息已收到，将在当前任务完成后处理。") so it NEVER leaks into QQ groups.
3. Smart pre-filtering before waking cc-connect:
   - Drops messages from self (`BOT_QQ_ID`) and official/ignored bots (`Q群管家`, etc.).
   - Drops ambient group messages that explicitly `@` someone else without `@`ing us
     (while still letting NapCat keep full group history & recording user memory).
   - While a group is busy: preserves priority queue for direct @/reply/name-calls
     and coalesces rapid-fire ambient chatter to the latest single message.
4. Receives instant turn-completion UDP notifications from `agy-acp-wrapper.py`
   (plus safety TTL fallback) to immediately release per-group busy gates.
5. Long outbound replies are rewritten into a merged-forward "chat record" card
   (send_group_forward_msg / send_private_forward_msg) so they don't flood the
   chat. The echo is kept, so cc-connect sees a normal reply; if NapCat rejects
   the forward card, the original plain message is sent instead.
6. Repeat chains (复读, see repeat_chain.py): once at least two people have
   posted the same message REPEAT_MIN_COUNT times in a row, that message goes to
   the model even while lurking is paced, and the model decides whether to join.
   Its answer FOLLOW_REPEAT is swapped here for an exact copy of the message.
   Other messages in the chain aren't dispatched at all.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import copy
import hashlib
import json
import os
import queue
import random
import re
import socket
import struct
import sys
import threading
import time
from urllib.parse import urlparse

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401  (loads bot.env before any setting is read)
import bot_permissions  # noqa: E402
import chat_history  # noqa: E402
import onebot_common  # noqa: E402
import qq_actions  # noqa: E402
import user_memory  # noqa: E402
import repeat_chain  # noqa: E402
import signal_filter  # noqa: E402

try:
    import bot_plugins  # noqa: E402
except Exception:
    bot_plugins = None

try:
    import group_requests  # noqa: E402
except Exception:
    group_requests = None


def _plugin_enabled(pid: str, default: bool = True) -> bool:
    """Fail-open hot-reloaded plugin toggle query."""
    if bot_plugins is None:
        return default
    try:
        return bool(bot_plugins.is_enabled(pid))
    except Exception:
        return default


def _plugin_setting(pid: str, key: str, default=None):
    """Fail-open hot-reloaded plugin setting query."""
    if bot_plugins is None:
        return default
    try:
        return bot_plugins.get_setting(pid, key, default)
    except Exception:
        return default


def _ambient_listen_enabled() -> bool:
    return bool(AMBIENT_LISTEN_ENABLED) and _plugin_enabled("ambient_listen")


def _sticker_vision_enabled() -> bool:
    return _plugin_enabled("multimodal_vision") and bool(
        _plugin_setting("multimodal_vision", "sticker_vision", True)
    )


def _history_archive_enabled() -> bool:
    return _plugin_enabled("chat_history_lookup") or bool(
        _plugin_setting("chat_history_lookup", "passive_archive", True)
    )


def _has_active_ws_hook(hook_name: str) -> bool:
    if bot_plugins is None:
        return False
    try:
        base_fn = getattr(bot_plugins.BotPlugin, hook_name, None)
        for inst in bot_plugins.list_plugins():
            if getattr(type(inst), hook_name, None) is not base_fn and bot_plugins.is_enabled(inst.id):
                return True
    except Exception:
        return True
    return False


def _apply_ws_inbound_hooks(obj: dict, raw: str, ctx: dict):
    """Run custom plugin WS inbound hooks (error-isolated). Returns (obj, raw, should_drop)."""
    if bot_plugins is None:
        return obj, raw, False
    snapshot = copy.deepcopy(obj) if _has_active_ws_hook("on_ws_inbound") else None
    try:
        new_obj, should_drop = bot_plugins.run_ws_inbound_hooks(obj, ctx)
    except Exception as exc:
        log(f"Plugin inbound hook error: {exc}")
        return obj, raw, False
    if should_drop:
        return obj, raw, True
    if not isinstance(new_obj, dict):
        new_obj = obj
    if new_obj is not obj or (snapshot is not None and new_obj != snapshot):
        return new_obj, json.dumps(new_obj, ensure_ascii=False), False
    return obj, raw, False


def _apply_ws_outbound_hooks(obj: dict, raw: str, ctx: dict):
    """Run custom plugin WS outbound hooks (error-isolated). Returns (obj, raw, should_drop)."""
    if bot_plugins is None:
        return obj, raw, False
    snapshot = copy.deepcopy(obj) if _has_active_ws_hook("on_ws_outbound") else None
    try:
        new_obj, should_drop = bot_plugins.run_ws_outbound_hooks(obj, ctx)
    except Exception as exc:
        log(f"Plugin outbound hook error: {exc}")
        return obj, raw, False
    if should_drop:
        return obj, raw, True
    if not isinstance(new_obj, dict):
        new_obj = obj
    if new_obj is not obj or (snapshot is not None and new_obj != snapshot):
        return new_obj, json.dumps(new_obj, ensure_ascii=False), False
    return obj, raw, False

# All identity/token settings come from bot.env (no hard-coded fallbacks)
LISTEN_HOST = os.environ.get("GUARD_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("GUARD_LISTEN_PORT", "3002"))
UDP_NOTIFY_PORT = int(os.environ.get("GUARD_UDP_PORT", "3003"))
UPSTREAM_WS_URL = os.environ.get("NAPCAT_WS_URL", "ws://127.0.0.1:3001")
NAPCAT_HTTP_URL = os.environ.get("NAPCAT_HTTP_URL", "http://127.0.0.1:3000").rstrip("/")
NAPCAT_TOKEN = os.environ.get("NAPCAT_TOKEN", "")
NAPCAT_WS_TOKEN = os.environ.get("NAPCAT_WS_TOKEN", "").strip() or NAPCAT_TOKEN


def _napcat_http_post(endpoint: str, payload: dict, timeout: float = 4.0):
    return onebot_common.napcat_api_post(
        NAPCAT_HTTP_URL, NAPCAT_TOKEN, endpoint, payload, timeout=timeout
    )

BOT_QQ_ID = os.environ.get("BOT_QQ_ID", "").strip()
ADMIN_QQ_IDS = {
    x.strip() for x in os.environ.get("ADMIN_QQ_IDS", "").split(",") if x.strip()
}
IGNORED_BOT_QQ_IDS = {
    x.strip()
    for x in os.environ.get("IGNORED_BOT_QQ_IDS", "2854196310").split(",")
    if x.strip()
}
IGNORED_BOT_NAMES = {
    x.strip().lower()
    for x in os.environ.get("IGNORED_BOT_NAMES", "q群管家").split(",")
    if x.strip()
}

DIRECT_CALL_NAMES = [
    x.strip().lower()
    for x in os.environ.get(
        "BOT_CALL_NAMES", "哈基米,及其猫,机器猫,本猫,紫毛猫,紫发猫"
    ).split(",")
    if x.strip()
]
SOFT_CALL_CUES = [
    x.strip().lower()
    for x in os.environ.get(
        "BOT_SOFT_CALL_CUES",
        "猫猫,小猫,小紫,紫毛,紫发,那只猫,某猫,咪咪,哈基,及其,猫娘",
    ).split(",")
    if x.strip()
]

# Safety TTL in case a turn hangs without sending UDP done signal.
# DMs get a longer one: the admin's DM is where long tasks run.
BUSY_TTL_SECS = float(os.environ.get("GUARD_BUSY_TTL_SECS", "120"))
DM_BUSY_TTL_SECS = float(os.environ.get("GUARD_DM_BUSY_TTL_SECS", "900"))
# Brief pause after silent NO_REPLY turn before draining next message
SILENT_DONE_DELAY_SECS = float(os.environ.get("GUARD_SILENT_DONE_DELAY_SECS", "0.25"))
# Settle pause after NapCat confirms outbound send_group_msg echo (catches multi-chunk + unlock)
POST_SEND_SETTLE_SECS = float(os.environ.get("GUARD_POST_SEND_SETTLE_SECS", "0.35"))
# Max time to wait for outbound send echo after agent turn completes
SEND_ECHO_WAIT_CAP_SECS = float(os.environ.get("GUARD_SEND_ECHO_WAIT_CAP_SECS", "6.0"))


def _env_flag(name, default):
    default_bool = str(default).strip().lower() not in ("", "0", "false", "no", "off")
    return onebot_common.env_bool(name, default=default_bool)


# Whether to dispatch unmentioned ambient group chatter (0 = only @bot/reply/name-calls/soft-cues/repeat)
AMBIENT_LISTEN_ENABLED = _env_flag("GUARD_AMBIENT_LISTEN", "1")
# Group chat whitelist: when enabled (1), only group_ids in GROUP_WHITELIST_IDS are forwarded
GROUP_WHITELIST_ENABLED = _env_flag("GROUP_WHITELIST_ENABLED", "0")
GROUP_WHITELIST_IDS = {
    x.strip()
    for x in os.environ.get("GROUP_WHITELIST_IDS", "").split(",")
    if x.strip()
}
# Minimum gap between dispatching unmentioned ambient turns per group
AMBIENT_DISPATCH_MIN_GAP_SECS = float(os.environ.get("GUARD_AMBIENT_GAP_SECS", "20.0"))
# Lurking back-off: every consecutive ambient turn the model answers with NO_REPLY
# doubles the gap above (20 -> 40 -> 80 -> 160 -> cap); the bot speaking, or
# anyone @/replying/calling it, resets it. 0 keeps the fixed gap.
AMBIENT_BACKOFF_ENABLED = _env_flag("GUARD_AMBIENT_BACKOFF", "1")
AMBIENT_MAX_GAP_SECS = float(os.environ.get("GUARD_AMBIENT_MAX_GAP_SECS", "300"))
def _int_env(name, default):
    raw = os.environ.get(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(str(raw).strip()))
    except ValueError:
        return default


def _float_env(name, default):
    raw = os.environ.get(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


# Hard cap on ambient (unaddressed) model wake-ups per group per rolling hour (0 = no cap)
AMBIENT_MAX_PER_HOUR = _int_env("GUARD_AMBIENT_MAX_PER_HOUR", 20)
# Window (secs) during which an admin who spoke in a group counts as "present/chatting", boosting liveliness
ADMIN_PRESENCE_WINDOW_SECS = max(0.0, _float_env("ADMIN_PRESENCE_WINDOW_SECS", 600.0))
# When enabled, every group message from an admin is treated as priority (never skipped/ignored)
ADMIN_GROUP_ALWAYS_REPLY = _env_flag("ADMIN_GROUP_ALWAYS_REPLY", "0")
# Unified AI speaking desire / talkativeness knob (0 = addressed-only, 50 = default 1.0x, 100 = ultra-chatty)
BOT_TALKATIVENESS = max(0, min(100, _int_env("BOT_TALKATIVENESS", 50)))


def _set_talkativeness_runtime(level: int) -> int:
    global BOT_TALKATIVENESS
    clamped = max(0, min(100, int(level)))
    bot_env.upsert_env_key("BOT_TALKATIVENESS", str(clamped))
    BOT_TALKATIVENESS = clamped
    return clamped


def compute_talkativeness_factors(level: int) -> dict:
    """Map BOT_TALKATIVENESS (0..100, 50=neutral 1.0x) to smooth rate/window multipliers."""
    t = max(0, min(100, int(level)))
    if t <= 0:
        return {
            "level": 0,
            "enabled": False,
            "gap_mult": 999.0,
            "quota_mult": 0.0,
            "conv_win_mult": 0.0,
            "disable_backoff": False,
            "tier_label": "高冷闭嘴（仅点名才回）",
        }
    if t <= 50:
        gap_mult = 1.0 + ((50 - t) / 50.0) * 1.4          # 2.4x at t=1 -> 1.0x at t=50
        quota_mult = 0.35 + (t / 50.0) * 0.65              # 0.36x at t=1 -> 1.0x at t=50
        conv_win_mult = 0.5 + (t / 50.0) * 0.5             # 0.51x at t=1 -> 1.0x at t=50
    else:
        gap_mult = 1.0 - ((t - 50) / 50.0) * 0.75          # 1.0x at t=50 -> 0.25x at t=100
        quota_mult = 1.0 + ((t - 50) / 50.0) * 2.5         # 1.0x at t=50 -> 3.5x at t=100
        conv_win_mult = 1.0 + ((t - 50) / 50.0) * 1.5      # 1.0x at t=50 -> 2.5x at t=100
    if t <= 30:
        tier_label = "安静高冷"
    elif t <= 64:
        tier_label = "自然均衡"
    elif t <= 84:
        tier_label = "活泼爱接话"
    else:
        tier_label = "超活跃水群王"
    return {
        "level": t,
        "enabled": True,
        "gap_mult": round(gap_mult, 4),
        "quota_mult": round(quota_mult, 4),
        "conv_win_mult": round(conv_win_mult, 4),
        "disable_backoff": t >= 85,
        "tier_label": tier_label,
    }
# Group reply pacing (debounce/coalesce delay in seconds, 0 = disabled) & hard per-minute/per-hour caps across all groups
# A short pause lets a sender finish typing a thought across multiple bubbles.
BURST_WAIT = max(0.0, min(10.0, _float_env("GUARD_BURST_WAIT_SECS", 3.5)))
GROUP_PACE_MIN_SECS = max(0.0, _float_env("GUARD_GROUP_PACE_MIN_SECS", 4.0))
GROUP_PACE_MAX_SECS = max(GROUP_PACE_MIN_SECS, _float_env("GUARD_GROUP_PACE_MAX_SECS", 5.5))
GROUP_MAX_PER_MIN = max(0, _int_env("GUARD_GROUP_MAX_PER_MIN", 8))
GROUP_MAX_PER_HOUR = max(0, _int_env("GUARD_GROUP_MAX_PER_HOUR", 65))
# Natural bubble splitting for replies > 20 chars (still counts as 1 LLM call & 1 rate-limit slot)
SPLIT_REPLY_ENABLED = _env_flag("GUARD_SPLIT_ENABLED", "1")
SPLIT_REPLY_MIN_CHARS = max(10, _int_env("GUARD_SPLIT_MIN_CHARS", 25))
SPLIT_REPLY_MAX_PARTS = max(1, min(8, _int_env("GUARD_SPLIT_MAX_PARTS", 2)))
SPLIT_DELAY_MIN_SECS = max(0.2, _float_env("GUARD_SPLIT_DELAY_MIN_SECS", 0.8))
SPLIT_DELAY_MAX_SECS = max(SPLIT_DELAY_MIN_SECS, _float_env("GUARD_SPLIT_DELAY_MAX_SECS", 1.6))
# Active conversation window & unlimited flag shared with wrapper (0 = no count cap during active convo)
ACTIVE_CONV_WINDOW_SECS = _float_env("ACTIVE_CONV_WINDOW_SECS", 60.0)
ACTIVE_CONV_MAX_PER_WINDOW = _int_env("ACTIVE_CONV_MAX_PER_WINDOW", 1)
ACTIVE_CONV_UNLIMITED = ACTIVE_CONV_MAX_PER_WINDOW <= 0
# Unaddressed image-only / sticker-only messages (vision calls are expensive):
# outside a conversation the bot just took part in, drop repeats of the same
# picture and allow at most IMAGE_AMBIENT_MAX per IMAGE_AMBIENT_WINDOW_SECS.
IMAGE_BUDGET_ENABLED = _env_flag("GUARD_IMAGE_BUDGET", "1")
IMAGE_CONVO_SECS = float(
    os.environ.get("GUARD_IMAGE_CONVO_SECS", "").strip()
    or os.environ.get("ACTIVE_CONV_WINDOW_SECS", "").strip()
    or "60"
)
IMAGE_DEDUP_SECS = float(os.environ.get("GUARD_IMAGE_DEDUP_SECS", "3600"))
IMAGE_AMBIENT_WINDOW_SECS = float(os.environ.get("GUARD_IMAGE_AMBIENT_WINDOW_SECS", "600"))
IMAGE_AMBIENT_MAX = int(os.environ.get("GUARD_IMAGE_AMBIENT_MAX", "1"))

_LIVE_ENV_LAST_CHECK = -10.0
_LIVE_ENV_MTIME = None


def _maybe_reload_live_guard_flags():
    """Hot-reload live group whitelist, ambient listen, pacing, rate-limit & silent notice flags when bot.env changes."""
    global AMBIENT_LISTEN_ENABLED, GROUP_WHITELIST_ENABLED, GROUP_WHITELIST_IDS, SILENT_IDLE_RESET
    global ADMIN_GROUP_ALWAYS_REPLY, BOT_TALKATIVENESS
    global GROUP_PACE_MIN_SECS, GROUP_PACE_MAX_SECS, GROUP_MAX_PER_MIN, GROUP_MAX_PER_HOUR
    global SPLIT_REPLY_ENABLED, SPLIT_REPLY_MIN_CHARS, SPLIT_REPLY_MAX_PARTS
    global _LIVE_ENV_LAST_CHECK, _LIVE_ENV_MTIME
    now = time.monotonic()
    if now - _LIVE_ENV_LAST_CHECK < 1.0:
        return
    _LIVE_ENV_LAST_CHECK = now
    try:
        st = os.stat(bot_env.ENV_FILE)
    except OSError:
        return
    if _LIVE_ENV_MTIME is not None and st.st_mtime == _LIVE_ENV_MTIME:
        return
    first_load = _LIVE_ENV_MTIME is None
    _LIVE_ENV_MTIME = st.st_mtime
    if first_load:
        return
    parsed = {}
    try:
        with open(bot_env.ENV_FILE, "r", encoding="utf-8-sig") as f:
            for line in f:
                item = bot_env._parse_line(line)
                if item:
                    parsed[item[0]] = item[1]
    except OSError:
        return

    def _to_flag(val, default):
        raw = parsed.get(val, default)
        return str(raw).strip().lower() not in ("", "0", "false", "no", "off")

    new_ambient = _to_flag("GUARD_AMBIENT_LISTEN", "1")
    new_admin_always = _to_flag("ADMIN_GROUP_ALWAYS_REPLY", "0")
    try:
        new_talk = max(0, min(100, int(float(str(parsed.get("BOT_TALKATIVENESS", BOT_TALKATIVENESS)).strip()))))
    except ValueError:
        new_talk = BOT_TALKATIVENESS
    new_wl_enabled = _to_flag("GROUP_WHITELIST_ENABLED", "0")
    new_wl_ids = {
        x.strip()
        for x in str(parsed.get("GROUP_WHITELIST_IDS", "")).split(",")
        if x.strip()
    }
    new_silent_idle = _to_flag("CC_SILENT_IDLE_RESET", "1")
    try:
        new_pace_min = max(0.0, float(str(parsed.get("GUARD_GROUP_PACE_MIN_SECS", GROUP_PACE_MIN_SECS)).strip()))
    except ValueError:
        new_pace_min = GROUP_PACE_MIN_SECS
    try:
        new_pace_max = max(new_pace_min, float(str(parsed.get("GUARD_GROUP_PACE_MAX_SECS", GROUP_PACE_MAX_SECS)).strip()))
    except ValueError:
        new_pace_max = max(new_pace_min, GROUP_PACE_MAX_SECS)
    try:
        new_max_per_min = max(0, int(float(str(parsed.get("GUARD_GROUP_MAX_PER_MIN", GROUP_MAX_PER_MIN)).strip())))
    except ValueError:
        new_max_per_min = GROUP_MAX_PER_MIN
    try:
        new_max_per_hour = max(0, int(float(str(parsed.get("GUARD_GROUP_MAX_PER_HOUR", GROUP_MAX_PER_HOUR)).strip())))
    except ValueError:
        new_max_per_hour = GROUP_MAX_PER_HOUR
    new_split_enabled = _to_flag("GUARD_SPLIT_ENABLED", "1")
    try:
        new_split_min = max(10, int(float(str(parsed.get("GUARD_SPLIT_MIN_CHARS", SPLIT_REPLY_MIN_CHARS)).strip())))
    except ValueError:
        new_split_min = SPLIT_REPLY_MIN_CHARS
    try:
        new_split_max = max(2, min(8, int(float(str(parsed.get("GUARD_SPLIT_MAX_PARTS", SPLIT_REPLY_MAX_PARTS)).strip()))))
    except ValueError:
        new_split_max = SPLIT_REPLY_MAX_PARTS
    if (
        new_ambient != AMBIENT_LISTEN_ENABLED
        or new_admin_always != ADMIN_GROUP_ALWAYS_REPLY
        or new_talk != BOT_TALKATIVENESS
        or new_wl_enabled != GROUP_WHITELIST_ENABLED
        or new_wl_ids != GROUP_WHITELIST_IDS
        or new_silent_idle != SILENT_IDLE_RESET
        or new_pace_min != GROUP_PACE_MIN_SECS
        or new_pace_max != GROUP_PACE_MAX_SECS
        or new_max_per_min != GROUP_MAX_PER_MIN
        or new_max_per_hour != GROUP_MAX_PER_HOUR
        or new_split_enabled != SPLIT_REPLY_ENABLED
        or new_split_min != SPLIT_REPLY_MIN_CHARS
        or new_split_max != SPLIT_REPLY_MAX_PARTS
    ):
        AMBIENT_LISTEN_ENABLED = new_ambient
        ADMIN_GROUP_ALWAYS_REPLY = new_admin_always
        BOT_TALKATIVENESS = new_talk
        GROUP_WHITELIST_ENABLED = new_wl_enabled
        GROUP_WHITELIST_IDS = new_wl_ids
        SILENT_IDLE_RESET = new_silent_idle
        GROUP_PACE_MIN_SECS = new_pace_min
        GROUP_PACE_MAX_SECS = new_pace_max
        GROUP_MAX_PER_MIN = new_max_per_min
        GROUP_MAX_PER_HOUR = new_max_per_hour
        SPLIT_REPLY_ENABLED = new_split_enabled
        SPLIT_REPLY_MIN_CHARS = new_split_min
        SPLIT_REPLY_MAX_PARTS = new_split_max
        log(
            f"Hot-reloaded live flags from bot.env: "
            f"ambient_listen={AMBIENT_LISTEN_ENABLED}, "
            f"talkativeness={BOT_TALKATIVENESS}, "
            f"admin_group_always_reply={ADMIN_GROUP_ALWAYS_REPLY}, "
            f"group_whitelist={GROUP_WHITELIST_ENABLED} ({len(GROUP_WHITELIST_IDS)} groups), "
            f"silent_idle_reset={SILENT_IDLE_RESET}, "
            f"group_pace={GROUP_PACE_MIN_SECS:.1f}-{GROUP_PACE_MAX_SECS:.1f}s, "
            f"group_limit={GROUP_MAX_PER_MIN}/min {GROUP_MAX_PER_HOUR}/hr, "
            f"split={SPLIT_REPLY_ENABLED}(>{SPLIT_REPLY_MIN_CHARS}c,max={SPLIT_REPLY_MAX_PARTS})"
        )


_SPLIT_SENT_RE = re.compile(r"(?<=[。！？!?；;…~～])\s*")
_SPLIT_CLAUSE_RE = re.compile(r"(?<=[，,、])\s*")


def split_text_into_bubbles(
    text: str,
    min_chars: int = 20,
    max_parts: int = 4,
) -> list[str]:
    """Split a reply longer than `min_chars` into natural QQ chat bubbles.

    Preserves URLs, code blocks, and short replies intact. Strips trailing commas
    at split boundaries so each bubble reads naturally like real QQ typing.
    """
    raw = str(text or "").strip()
    if len(raw) <= min_chars:
        return [raw] if raw else []
    # Never split code blocks, URLs, or structured billing reports
    if "```" in raw or "http://" in raw or "https://" in raw or raw.startswith("📊"):
        return [raw]

    # Step 1: Split on explicit newlines first
    units: list[str] = []
    for para in re.split(r"\n+", raw):
        p = para.strip()
        if not p:
            continue
        # Step 2: Split sentences at strong punctuation
        sents = [s.strip() for s in _SPLIT_SENT_RE.split(p) if s.strip()]
        for s in sents:
            if len(s) > min_chars:
                # Step 3: Split long sentences at commas/clauses
                clauses = [c.strip() for c in _SPLIT_CLAUSE_RE.split(s) if c.strip()]
                if len(clauses) > 1:
                    units.extend(clauses)
                    continue
            units.append(s)

    # Clean dangling commas and stiff Chinese periods at bubble ends (keep ! ? ~ … etc.)
    cleaned: list[str] = []
    for u in units:
        u2 = re.sub(r"[，,、。]+$", "", u).strip()
        if u2:
            cleaned.append(u2)
    if len(cleaned) <= 1:
        # Fallback: single long unpunctuated Chinese sentence (> min_chars + 8)
        if len(raw) >= min_chars + 10:
            mid = len(raw) // 2
            # Try splitting on a space near the middle if present
            sp = raw.find(" ", max(6, mid - 6), min(len(raw) - 6, mid + 6))
            if sp > 0:
                return [raw[:sp].strip(), raw[sp + 1 :].strip()]
        return [raw]

    # Step 4: Merge tiny fragments (<= 5 chars) into neighbor so no lonely "喵" bubble appears
    merged: list[str] = []
    for u in cleaned:
        if merged and len(u) <= 5:
            sep = "" if merged[-1][-1:] in "。！？!?；;…~～，,、" else "，"
            merged[-1] = f"{merged[-1]}{sep}{u}"
        elif merged and len(merged[-1]) <= 5:
            sep = "" if merged[-1][-1:] in "。！？!?；;…~～，,、" else "，"
            merged[-1] = f"{merged[-1]}{sep}{u}"
        else:
            merged.append(u)

    # Step 5: Pack into natural bubbles targeting ~min_chars, capped at max_parts
    if len(merged) <= 1:
        return [raw]

    # First pack short adjacent pieces if total stays <= min_chars (while still producing >= 2 bubbles)
    packed: list[str] = []
    for piece in merged:
        if (
            packed
            and len(packed[-1]) + len(piece) + 1 <= min_chars
            and (len(packed) > 1 or len(merged) > 2)
        ):
            sep = "" if packed[-1][-1:] in "。！？!?；;…~～" else "，"
            packed[-1] = f"{packed[-1]}{sep}{piece}"
        else:
            packed.append(piece)

    # Enforce max_parts by merging tail pieces cleanly
    while len(packed) > max_parts:
        tail = packed.pop()
        sep = "" if packed[-1][-1:] in "。！？!?；;…~～" else "，"
        packed[-1] = f"{packed[-1]}{sep}{tail}"

    return packed if len(packed) >= 2 else [raw]


def split_outbound_for_bubbles(
    obj: dict,
    min_chars: int = 20,
    max_parts: int = 4,
) -> tuple[dict, list[str]]:
    """Split an outbound OneBot send action into (first_bubble_obj, followup_texts).

    Preserves leading `reply`/`at` segments on the first bubble and skips messages
    containing images/stickers/files/records or CQ codes.
    """
    if not isinstance(obj, dict):
        return obj, []
    params = obj.get("params")
    if not isinstance(params, dict):
        return obj, []
    msg = params.get("message")

    if isinstance(msg, str):
        if "[CQ:" in msg:
            return obj, []
        parts = split_text_into_bubbles(msg, min_chars=min_chars, max_parts=max_parts)
        if len(parts) <= 1:
            return obj, []
        new_obj = copy.deepcopy(obj)
        new_obj["params"]["message"] = parts[0]
        return new_obj, parts[1:]

    if isinstance(msg, list):
        prefix_segs = []
        text_chunks = []
        seen_text = False
        for seg in msg:
            if not isinstance(seg, dict):
                return obj, []
            st = seg.get("type")
            if st in ("reply", "at") and not seen_text:
                prefix_segs.append(seg)
            elif st == "text":
                seen_text = True
                t = str((seg.get("data") or {}).get("text") or "")
                if "[CQ:" in t:
                    return obj, []
                text_chunks.append(t)
            else:
                # Contains image/mface/face/record/file/etc. -> leave intact
                return obj, []
        full_text = "".join(text_chunks).strip()
        parts = split_text_into_bubbles(full_text, min_chars=min_chars, max_parts=max_parts)
        if len(parts) <= 1:
            return obj, []
        new_obj = copy.deepcopy(obj)
        first_segs = list(prefix_segs) + [{"type": "text", "data": {"text": parts[0]}}]
        new_obj["params"]["message"] = first_segs
        return new_obj, parts[1:]

    return obj, []


# Long replies -> merged-forward chat record card (see build_forward_request)
FORWARD_LONG_MSG_GROUP = _env_flag("FORWARD_LONG_MSG_GROUP", "1")
FORWARD_LONG_MSG_DM = _env_flag("FORWARD_LONG_MSG_DM", "0")
# "Long" = more than this many characters, or more than this many lines
FORWARD_MIN_CHARS = int(os.environ.get("FORWARD_MIN_CHARS", "300"))
FORWARD_MIN_LINES = int(os.environ.get("FORWARD_MIN_LINES", "12"))
# Each bubble inside the card holds at most this many characters
FORWARD_NODE_MAX_CHARS = max(100, int(os.environ.get("FORWARD_NODE_MAX_CHARS", "800")))
FORWARD_NICKNAME = (
    os.environ.get("FORWARD_NICKNAME", "").strip()
    or next(
        (x.strip() for x in os.environ.get("BOT_CALL_NAMES", "").split(",") if x.strip()),
        "",
    )
    or "哈基米"
)

BLOCKED_OUTBOUND_PATTERNS = (
    "消息已收到，将在当前任务完成后处理",
    "訊息已收到，將在目前任務完成後處理",
    "Message received — will process",
    "Message received, will process",
    "消息队列已满",
    "訊息佇列已滿",
    "Message queue is full",
    "上一个请求仍在处理中",
    "上一個請求仍在處理中",
    "Previous request still processing",
    "不是 cc-connect 命令",
    "不是 cc-connect 指令",
    "is not a cc-connect command",
    "已转发给 Agent 处理",
    "已轉發給 Agent 處理",
    "Forwarded to Agent",
)

# Belt-and-suspenders filter for cc-connect's idle auto-reset notices
# (MsgSessionAutoResetIdle / MsgSessionClosingGraceful) even if an unpatched
# cc-connect binary is used. Respects CC_SILENT_IDLE_RESET (default 1).
SILENT_IDLE_RESET = _env_flag("CC_SILENT_IDLE_RESET", "1")
_IDLE_RESET_OUTBOUND_RE = re.compile(
    r"^(?:"
    r"⏰\s*因空闲超过\s*\d+\s*分钟，已自动切换到新会话。"
    r"|⏰\s*因閒置超過\s*\d+\s*分鐘，已自動切換到新會話。"
    r"|⏰\s*Session auto-reset after\s+\d+\s+minute\(s\) of inactivity\."
    r"|⏰\s*\d+\s*分以上操作がなかったため、新しいセッションに自動切り替えました。"
    r"|⏰\s*La sesión se reinició automáticamente tras\s+\d+\s+minuto\(s\) de inactividad\."
    r"|⏳\s*正在结束上一个会话（通常几秒钟，最多2分钟）。新会话将自动启动。"
    r"|⏳\s*正在結束上一個會話（通常幾秒鐘，最多2分鐘）。新會話將自動啟動。"
    r"|⏳\s*Wrapping up your previous session \(usually a few seconds, up to 2 minutes\)\. Your new session will start automatically\."
    r"|⏳\s*前のセッションを終了中です（通常は数秒、最大2分）。新しいセッションは自動的に開始されます。"
    r"|⏳\s*Cerrando la sesión anterior \(normalmente unos segundos, hasta 2 minutos\)\. La nueva sesión se iniciará automáticamente\."
    r")$"
)

# Belt-and-suspenders filter for agy/CLI raw executor error leaks in outbound QQ messages.
_UPSTREAM_LEAK_OUTBOUND_RE = re.compile(
    r"^(?:⚠[\ufe0e\ufe0f]?\s*)?(?:"
    r"agent executor error\s*:"
    r"|A response attempt was discarded\b"
    r"|Output retries exhausted after \d+ attempts\b"
    r"|(?:Account )?Verification Required\b"
    r"|Authentication Required\b"
    r"|UNAUTHENTICATED\b"
    r"|PERMISSION_DENIED\b"
    r"|RESOURCE_EXHAUSTED\b"
    r"|Quota exceeded\b"
    r"|Rate limit exceeded\b"
    r"|Too Many Requests\b"
    r"|Service Unavailable\b"
    r")",
    re.IGNORECASE,
)

# cc-connect's permission prompt and its "still waiting" hint (core/i18n.go
# MsgPermissionPrompt / MsgPermissionHint) both end with this choice line.
# While one is outstanding the turn is blocked on the user's reply, so that
# reply must skip the busy gate (cc-connect answers it before the session lock).
PERMISSION_PROMPT_MARKERS = (
    "**允许** / **拒绝** / **允许所有**",
    "**允許** / **拒絕** / **允許所有**",
    "**allow** / **deny** / **allow all**",
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [ws-guard] {msg}", flush=True)


_SKIPPED_MEM_QUEUE = queue.Queue(maxsize=512)
_SKIPPED_MEM_WORKER_LOCK = threading.Lock()
_SKIPPED_MEM_WORKER_STARTED = False


def _skipped_memory_worker():
    """Dedicated background thread persisting skipped group messages to SQLite."""
    while True:
        item = _SKIPPED_MEM_QUEUE.get()
        try:
            if not isinstance(item, dict):
                continue
            user_memory.record_chat_message(
                chat_key=f"g:{item['group_id']}",
                role="user",
                text=item["plain_text"],
                sender_uid=item["user_id"],
                sender_name=item["sender_name"],
                is_group=True,
                group_id=item["group_id"],
                auto_consolidate=bool(item.get("auto_consolidate", True)),
            )
        except Exception as exc:
            log(f"Async record_skipped memory error: {exc}")
        finally:
            _SKIPPED_MEM_QUEUE.task_done()


def _ensure_skipped_memory_worker():
    global _SKIPPED_MEM_WORKER_STARTED
    if _SKIPPED_MEM_WORKER_STARTED:
        return
    with _SKIPPED_MEM_WORKER_LOCK:
        if _SKIPPED_MEM_WORKER_STARTED:
            return
        worker = threading.Thread(
            target=_skipped_memory_worker,
            daemon=True,
            name="ws-guard-mem-writer",
        )
        worker.start()
        _SKIPPED_MEM_WORKER_STARTED = True


# ---------------------------------------------------------------------------
# Minimal RFC 6455 Async WebSocket framing (stdlib only, zero dependencies)
# ---------------------------------------------------------------------------

class WSClosed(Exception):
    pass


class AsyncWS:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, is_client: bool):
        self.reader = reader
        self.writer = writer
        self.is_client = is_client
        self._write_lock = asyncio.Lock()
        self.closed = False

    async def send_frame(self, opcode: int, payload: bytes):
        if self.closed:
            raise WSClosed()
        async with self._write_lock:
            if self.closed:
                raise WSClosed()
            fin_op = 0x80 | (opcode & 0x0F)
            length = len(payload)
            mask_bit = 0x80 if self.is_client else 0x00
            header = bytearray([fin_op])
            if length < 126:
                header.append(mask_bit | length)
            elif length < 65536:
                header.append(mask_bit | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(mask_bit | 127)
                header.extend(struct.pack("!Q", length))
            if self.is_client:
                mask = os.urandom(4)
                header.extend(mask)
                masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
                self.writer.write(bytes(header) + masked)
            else:
                self.writer.write(bytes(header) + payload)
            await self.writer.drain()

    async def send_text(self, text: str):
        await self.send_frame(0x1, text.encode("utf-8"))

    async def send_pong(self, payload: bytes = b""):
        await self.send_frame(0xA, payload)

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass

    async def recv_text(self) -> str:
        fragments = []
        while True:
            try:
                hdr = await self.reader.readexactly(2)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                raise WSClosed()
            b1, b2 = hdr[0], hdr[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            try:
                if length == 126:
                    length = struct.unpack("!H", await self.reader.readexactly(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
                mask = await self.reader.readexactly(4) if masked else None
                payload = await self.reader.readexactly(length) if length else b""
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                raise WSClosed()

            if masked and mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                raise WSClosed()
            if opcode == 0x9:  # ping
                try:
                    await self.send_pong(payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")


async def ws_client_connect(url: str, token: str = "") -> AsyncWS:
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    use_ssl = parsed.scheme.lower() == "wss"
    reader, writer = await asyncio.open_connection(host, port, ssl=use_ssl if use_ssl else None)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        headers = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if token:
            headers.append(f"Authorization: Bearer {token}")
        req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8")
        writer.write(req)
        await writer.drain()

        status_line = await reader.readline()
        if b"101" not in status_line:
            raise ConnectionError(f"Upstream WS upgrade failed: {status_line!r}")
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
        return AsyncWS(reader, writer, is_client=True)
    except BaseException:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        raise


async def ws_server_handshake(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> AsyncWS:
    req_line = await reader.readline()
    if not req_line:
        raise WSClosed()
    headers = {}
    while True:
        line = await reader.readline()
        if not line or line in (b"\r\n", b"\n"):
            break
        if b":" in line:
            k, v = line.decode("latin1").split(":", 1)
            headers[k.strip().lower()] = v.strip()

    ws_key = headers.get("sec-websocket-key", "")
    if not ws_key:
        writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        raise WSClosed()

    accept = base64.b64encode(
        hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
    ).decode("ascii")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    ).encode("ascii")
    writer.write(resp)
    await writer.drain()
    return AsyncWS(reader, writer, is_client=False)


# ---------------------------------------------------------------------------
# OneBot v11 message classification & guard state
# ---------------------------------------------------------------------------

def extract_outbound_text(params: dict) -> str:
    msg = params.get("message")
    if isinstance(msg, str):
        return msg
    if isinstance(msg, list):
        parts = []
        for seg in msg:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(str((seg.get("data") or {}).get("text", "")))
        return "".join(parts)
    return ""


def is_blocked_outbound(obj: dict) -> bool:
    action = obj.get("action")
    if action not in ("send_group_msg", "send_private_msg", "send_msg"):
        return False
    params = obj.get("params") or {}
    txt = extract_outbound_text(params)
    if any(pat in txt for pat in BLOCKED_OUTBOUND_PATTERNS):
        return True
    if SILENT_IDLE_RESET and _IDLE_RESET_OUTBOUND_RE.match(txt.strip()):
        return True
    # A string OneBot message can contain a leading reply tag. Array messages
    # already had all non-text segments removed by extract_outbound_text.
    notice = txt.strip()
    if isinstance(params.get("message"), str) and str(params.get("auto_escape")).lower() != "true":
        notice = re.sub(r"^\[CQ:reply,[^\]]+\]\s*", "", notice, count=1)
    if _UPSTREAM_LEAK_OUTBOUND_RE.match(notice) or onebot_common.is_agy_network_notice(notice):
        return True
    return False


def is_permission_prompt(params: dict) -> bool:
    txt = extract_outbound_text(params)
    return any(m in txt for m in PERMISSION_PROMPT_MARKERS)


SEND_ACTIONS = ("send_group_msg", "send_private_msg", "send_msg")


def _cq_unescape(text: str) -> str:
    # Same unescaping NapCat applies to the text parts of a CQ-code string message
    return onebot_common.unescape_cq_value(text, unescape_comma=False)


def outbound_pure_text(params: dict, allow_leading_reply: bool = False):
    """Text of an outbound message that is nothing but text, else None.

    Anything with a CQ code or a non-text segment (image, file, @, reply ...) is
    left alone: those can't be carried into a forward card unchanged, except
    that `allow_leading_reply=True` permits dropping a leading `reply` segment
    so long replies still pack into a merged-forward card.
    """
    msg = params.get("message")
    if isinstance(msg, str):
        if "[CQ:" in msg:
            return None
        auto_escape = params.get("auto_escape")
        if auto_escape is True or str(auto_escape).lower() == "true":
            return msg
        return _cq_unescape(msg)
    if isinstance(msg, list) and msg:
        parts = []
        seen_text = False
        for seg in msg:
            if not isinstance(seg, dict):
                return None
            st = seg.get("type")
            if allow_leading_reply and not seen_text and st == "reply":
                continue
            if st != "text":
                return None
            seen_text = True
            parts.append(str((seg.get("data") or {}).get("text", "")))
        return "".join(parts) if parts else None
    return None


def is_long_text(text: str) -> bool:
    text = text.strip()
    return len(text) > FORWARD_MIN_CHARS or text.count("\n") + 1 > FORWARD_MIN_LINES


def _hard_split(text: str, max_chars: int):
    """Split by lines, then cut lines that alone exceed max_chars."""
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > max_chars:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:max_chars])
            line = line[max_chars:]
        if cur and len(cur) + 1 + len(line) > max_chars:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def split_forward_nodes(text: str, max_chars: int = None):
    """Split a long reply into chat-bubble sized pieces.

    Paragraph (blank line) boundaries are preferred, a ``` code block is never
    split at its inner blank lines, and small paragraphs are packed together.
    """
    max_chars = max_chars or FORWARD_NODE_MAX_CHARS
    paras, cur, in_code = [], [], False
    for line in text.strip().split("\n"):
        if line.strip().startswith("```"):
            in_code = not in_code
        if not line.strip() and not in_code:
            if cur:
                paras.append("\n".join(cur).strip("\n"))
                cur = []
            continue
        cur.append(line)
    if cur:
        paras.append("\n".join(cur).strip("\n"))

    nodes, buf = [], ""
    for para in paras:
        pieces = [para] if len(para) <= max_chars else _hard_split(para, max_chars)
        for piece in pieces:
            if buf and len(buf) + 2 + len(piece) > max_chars:
                nodes.append(buf)
                buf = piece
            else:
                buf = f"{buf}\n\n{piece}" if buf else piece
    if buf:
        nodes.append(buf)
    return [n for n in nodes if n.strip()] or [text]


def build_forward_request(obj: dict, actor_role: str = "member"):
    """Rewrite a long pure-text send_*_msg into a merged-forward request.

    Returns the new request dict (same echo), or None to send the original.
    """
    if not _plugin_enabled("long_msg_forward"):
        return None
    action = obj.get("action")
    if action not in SEND_ACTIONS:
        return None
    params = obj.get("params") or {}
    group_id = params.get("group_id")
    user_id = params.get("user_id")
    msg_type = params.get("message_type")
    if action == "send_group_msg" or (
        action == "send_msg" and (msg_type == "group" or (not msg_type and group_id))
    ):
        if not group_id:
            return None
        gid_str = str(group_id).strip()
        eff = bot_permissions.resolve_capability("forward_long_msg", group_id=gid_str)
        perm_ok = bot_permissions.is_allowed(
            "forward_long_msg", actor_role=actor_role, group_id=gid_str, is_dm=False
        )
        if not perm_ok:
            return None
        if not FORWARD_LONG_MSG_GROUP and not eff.get("overridden"):
            return None
        new_action, target = "send_group_forward_msg", {"group_id": group_id}
    else:
        if not user_id or not FORWARD_LONG_MSG_DM:
            return None
        if not bot_permissions.is_allowed(
            "forward_long_msg", actor_role=actor_role, group_id=None, is_dm=True
        ):
            return None
        new_action, target = "send_private_forward_msg", {"user_id": user_id}

    text = outbound_pure_text(params, allow_leading_reply=True)
    if text is None or not is_long_text(text):
        return None

    sender = {"user_id": BOT_QQ_ID, "nickname": FORWARD_NICKNAME} if BOT_QQ_ID else {
        "nickname": FORWARD_NICKNAME
    }
    nodes = [
        {"type": "node", "data": dict(sender, content=[{"type": "text", "data": {"text": piece}}])}
        for piece in split_forward_nodes(text)
    ]
    req = {"action": new_action, "params": dict(target, messages=nodes)}
    if "echo" in obj:
        req["echo"] = obj["echo"]
    return req


def api_response_ok(obj: dict) -> bool:
    try:
        retcode = int(obj.get("retcode", 0) or 0)
    except (TypeError, ValueError):
        retcode = -1
    return retcode == 0 and str(obj.get("status", "ok")).lower() != "failed"


def _defang_non_admin_slash_command(obj: dict, raw: str) -> tuple[dict, str]:
    """Replace leading ASCII '/' in a non-admin message with full-width '／' so
    cc-connect never invokes its slash-command parser or emits unknown-command notices."""
    if not isinstance(obj, dict):
        return obj, raw
    new_obj = copy.deepcopy(obj)
    changed = False
    msg = new_obj.get("message")
    if isinstance(msg, list):
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            if seg.get("type") == "text":
                data = seg.get("data") or {}
                txt = str(data.get("text") or "")
                stripped = txt.lstrip()
                if stripped.startswith("/"):
                    lead_ws = txt[: len(txt) - len(stripped)]
                    data["text"] = lead_ws + "／" + stripped[1:]
                    seg["data"] = data
                    changed = True
                if stripped:
                    break
    elif isinstance(msg, str):
        m = re.match(r"^((?:\s|\[CQ:[^\]]+\])*)/", msg)
        if m:
            new_obj["message"] = m.group(1) + "／" + msg[m.end() :]
            changed = True
    rm = new_obj.get("raw_message")
    if isinstance(rm, str):
        m_rm = re.match(r"^((?:\s|\[CQ:[^\]]+\])*)/", rm)
        if m_rm:
            new_obj["raw_message"] = m_rm.group(1) + "／" + rm[m_rm.end() :]
            changed = True
    if not changed:
        return obj, raw
    return new_obj, json.dumps(new_obj, ensure_ascii=False)


def normalize_inbound_mface(obj: dict, raw: str) -> str:
    """Convert OneBot `mface` (QQ market sticker) segments with URLs into `image`
    segments so cc-connect downloads them just like regular images/stickers.
    Returns `raw` unchanged when no `mface` segment is present or sticker vision is disabled.
    """
    if not _sticker_vision_enabled():
        return raw
    msg = obj.get("message")
    if not isinstance(msg, list):
        return raw
    changed = False
    new_segs = []
    for seg in msg:
        if isinstance(seg, dict) and seg.get("type") == "mface":
            dt = seg.get("data") or {}
            url = str(dt.get("url") or "").strip()
            summary = str(dt.get("summary") or "").strip()
            if url:
                new_segs.append(
                    {
                        "type": "image",
                        "data": {
                            "url": url,
                            "summary": summary or "[商城表情]",
                            "sub_type": 1,
                        },
                    }
                )
                changed = True
                continue
            elif summary:
                new_segs.append({"type": "text", "data": {"text": summary}})
                changed = True
                continue
        new_segs.append(seg)
    if not changed:
        return raw
    patched = dict(obj)
    patched["message"] = new_segs
    return json.dumps(patched, ensure_ascii=False)


_URL_FILEID_RE = re.compile(r"[?&]fileid=([^&]+)")


def image_fingerprints(segments) -> list:
    """Stable ids for the pictures in a message (same picture -> same id).

    image: NapCat's `file` (an md5-style name) / file_unique / file_id, else the
    url's fileid parameter (rkey changes per fetch, so never the whole url);
    mface: package + emoji id.
    """
    fps = []
    if not isinstance(segments, list):
        return fps
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        st = seg.get("type", "")
        dt = seg.get("data") or {}
        fp = ""
        if st == "image":
            for k in ("file_unique", "file", "file_id"):
                v = str(dt.get(k) or "").strip()
                if v and not v.startswith(("http://", "https://", "base64://")):
                    fp = "img:" + v.lower()
                    break
            if not fp:
                m = _URL_FILEID_RE.search(str(dt.get("url") or ""))
                if m:
                    fp = "img:" + m.group(1)
        elif st == "mface":
            eid = str(dt.get("emoji_id") or "").strip()
            if eid:
                fp = f"mface:{str(dt.get('emoji_package_id') or '').strip()}:{eid}"
        if fp and fp not in fps:
            fps.append(fp)
    return fps


class AmbientGate:
    """Per-group pacing of unaddressed (lurking) model turns. Pure state, no I/O.

    - gap: base gap doubled per consecutive ambient NO_REPLY turn, capped
    - hourly cap on ambient dispatches
    - image-only messages outside a live conversation: de-dup + small budget
    """

    MAX_STREAK = 10

    def __init__(
        self,
        base_gap=AMBIENT_DISPATCH_MIN_GAP_SECS,
        max_gap=AMBIENT_MAX_GAP_SECS,
        max_per_hour=AMBIENT_MAX_PER_HOUR,
        backoff=AMBIENT_BACKOFF_ENABLED,
        image_budget=IMAGE_BUDGET_ENABLED,
        image_convo_secs=IMAGE_CONVO_SECS,
        image_dedup_secs=IMAGE_DEDUP_SECS,
        image_window_secs=IMAGE_AMBIENT_WINDOW_SECS,
        image_max=IMAGE_AMBIENT_MAX,
        active_conv_secs=None,
        active_conv_unlimited=False,
    ):
        self.base_gap = max(0.0, float(base_gap))
        self.max_gap = max(self.base_gap, float(max_gap))
        self.max_per_hour = int(max_per_hour)
        self.backoff = bool(backoff)
        self.image_budget = bool(image_budget)
        self.image_convo_secs = float(image_convo_secs)
        self.active_conv_secs = (
            self.image_convo_secs if active_conv_secs is None else float(active_conv_secs)
        )
        self.active_conv_unlimited = bool(active_conv_unlimited)
        self.image_dedup_secs = float(image_dedup_secs)
        self.image_window_secs = float(image_window_secs)
        self.image_max = int(image_max)
        self.last_dispatch = {}
        self.silent_streak = {}
        self.dispatch_hist = collections.defaultdict(collections.deque)
        self.image_hist = collections.defaultdict(collections.deque)
        self.image_seen = collections.defaultdict(collections.OrderedDict)
        self.last_bot_spoke = {}
        self._cap_logged_at = {}

    def current_gap(self, chat_key: str) -> float:
        streak = self.silent_streak.get(chat_key, 0) if self.backoff else 0
        return min(self.base_gap * (2 ** streak), self.max_gap) if streak else self.base_gap

    def in_convo(self, chat_key: str, now: float) -> bool:
        ts = self.last_bot_spoke.get(chat_key, 0.0)
        return ts > 0 and (now - ts) < self.image_convo_secs

    def in_active_convo(self, chat_key: str, now: float) -> bool:
        ts = self.last_bot_spoke.get(chat_key, 0.0)
        return self.active_conv_secs > 0 and ts > 0 and (now - ts) < self.active_conv_secs

    @staticmethod
    def _trim(dq, now, window):
        while dq and now - dq[0] >= window:
            dq.popleft()

    def _image_check(self, chat_key, now, fingerprints, commit: bool = True):
        """(ok, reason). Records every sighting when commit=True so a picture is judged once per dedup window."""
        seen = self.image_seen[chat_key]
        for fp, ts in list(seen.items()):
            if now - ts < self.image_dedup_secs:
                break
            seen.pop(fp, None)
        dup = any(
            fp in seen and now - seen[fp] < self.image_dedup_secs for fp in fingerprints
        )
        if commit:
            for fp in fingerprints:
                seen.pop(fp, None)
                seen[fp] = now
            while len(seen) > 300:
                seen.popitem(last=False)
        if dup:
            return False, "image_dup"
        hist = self.image_hist[chat_key]
        self._trim(hist, now, self.image_window_secs)
        if self.image_max <= 0 or len(hist) >= self.image_max:
            return False, "image_budget"
        return True, ""

    def allow(
        self,
        chat_key: str,
        now: float,
        image_only=False,
        fingerprints=(),
        admin_present: bool = False,
        commit: bool = True,
        talkativeness: int = 50,
    ) -> tuple:
        """Decide (and on commit=True record) one ambient dispatch. Returns (ok, reason)."""
        tf = compute_talkativeness_factors(talkativeness)
        if not tf["enabled"]:
            return False, "talkativeness_zero"

        eff_conv_secs = self.image_convo_secs * tf["conv_win_mult"]
        in_img_convo = (
            self.last_bot_spoke.get(chat_key, 0.0) > 0
            and (now - self.last_bot_spoke.get(chat_key, 0.0)) < eff_conv_secs
        )
        counts_image = bool(image_only and self.image_budget and not in_img_convo)
        if counts_image:
            ok, reason = self._image_check(chat_key, now, list(fingerprints or ()), commit=commit)
            if not ok:
                return False, reason
        last = self.last_dispatch.get(chat_key, 0.0)
        if tf["disable_backoff"]:
            base_gap = self.base_gap * tf["gap_mult"]
        else:
            base_gap = self.current_gap(chat_key) * tf["gap_mult"]
        min_adm_gap = 6.0 if tf["level"] >= 85 else 12.0
        eff_gap = max(min_adm_gap, base_gap * 0.45) if (admin_present and base_gap > 0) else base_gap
        if last > 0 and (now - last) < eff_gap:
            return False, "gap"
        eff_act_secs = self.active_conv_secs * tf["conv_win_mult"]
        in_act_convo = (
            eff_act_secs > 0
            and self.last_bot_spoke.get(chat_key, 0.0) > 0
            and (now - self.last_bot_spoke.get(chat_key, 0.0)) < eff_act_secs
        )
        bypass_hour_cap = bool(self.active_conv_unlimited and in_act_convo)
        hist = self.dispatch_hist[chat_key]
        self._trim(hist, now, 3600.0)
        scaled_hour = (
            max(1, int(round(self.max_per_hour * tf["quota_mult"])))
            if self.max_per_hour > 0
            else 0
        )
        eff_max_hour = (scaled_hour * 2) if (admin_present and scaled_hour > 0) else scaled_hour
        if not bypass_hour_cap and eff_max_hour > 0 and len(hist) >= eff_max_hour:
            if commit and now - self._cap_logged_at.get(chat_key, 0.0) > 600:
                self._cap_logged_at[chat_key] = now
                log(f"Ambient hourly cap reached in {chat_key} ({eff_max_hour}/h); lurking quietly")
            return False, "hour_cap"
        if commit:
            self.last_dispatch[chat_key] = now
            if not bypass_hour_cap:
                hist.append(now)
            if counts_image:
                self.image_hist[chat_key].append(now)
        return True, ""

    def _set_streak(self, chat_key: str, value: int):
        old = self.silent_streak.get(chat_key, 0)
        value = max(0, min(int(value), self.MAX_STREAK))
        if value == old:
            return
        old_gap = self.current_gap(chat_key)
        if value:
            self.silent_streak[chat_key] = value
        else:
            self.silent_streak.pop(chat_key, None)
        new_gap = self.current_gap(chat_key)
        if self.backoff and new_gap != old_gap:
            log(f"Ambient back-off {chat_key}: streak {old} -> {value}, gap {old_gap:.0f}s -> {new_gap:.0f}s")

    def on_turn_done(self, chat_key: str, silent: bool, woke_model: bool, ambient: bool):
        if not silent:
            self._set_streak(chat_key, 0)
        elif woke_model and ambient:
            self._set_streak(chat_key, self.silent_streak.get(chat_key, 0) + 1)

    def on_addressed(self, chat_key: str):
        self._set_streak(chat_key, 0)

    def on_bot_spoke(self, chat_key: str, now: float):
        self.last_bot_spoke[chat_key] = now
        self._set_streak(chat_key, 0)


def analyze_inbound_group_event(obj: dict, bot_msg_ids: set):
    """Classify a OneBot group message event.

    Returns dict:
      ignore: bool (drop completely)
      priority: bool (explicit @bot, reply to bot, direct name, or admin slash cmd)
      soft_call: bool (sounds like calling bot)
      mentioned_other_only: bool
      group_id: str
      user_id: str
      sender_name: str
      plain_text: str
    """
    uid = str(obj.get("user_id", ""))
    gid = str(obj.get("group_id", ""))
    sender = obj.get("sender") or {}
    sender_name = (sender.get("card") or sender.get("nickname") or uid).strip()

    res = {
        "ignore": False,
        "priority": False,
        "soft_call": False,
        "mentioned_other_only": False,
        "group_id": gid,
        "user_id": uid,
        "sender_name": sender_name,
        "message_id": str(obj.get("message_id") or "").strip(),
        "plain_text": "",
        # Picture(s) with no meaningful text, and stable ids of those pictures
        "image_only": False,
        "image_fps": [],
        "bare_at_or_reply": False,
    }

    if (BOT_QQ_ID and uid == BOT_QQ_ID) or uid in IGNORED_BOT_QQ_IDS:
        res["ignore"] = True
        return res
    if sender_name.lower() in IGNORED_BOT_NAMES:
        res["ignore"] = True
        return res

    msg = obj.get("message")
    text_parts = []
    has_image = False
    has_media = False
    mentioned_bot = False
    mentioned_other = False
    replied_to_bot = False
    sticker_vision_on = _sticker_vision_enabled()

    if isinstance(msg, list):
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            st = seg.get("type", "")
            dt = seg.get("data") or {}
            if st == "text":
                text_parts.append(str(dt.get("text", "")))
            elif st == "at":
                qq = str(dt.get("qq", ""))
                if BOT_QQ_ID and qq == BOT_QQ_ID:
                    mentioned_bot = True
                elif qq and qq != "all":
                    mentioned_other = True
            elif st == "reply":
                rid = str(dt.get("id", ""))
                if rid and rid in bot_msg_ids:
                    replied_to_bot = True
            elif st == "image":
                has_image = True
                has_media = True
            elif st == "mface":
                if sticker_vision_on:
                    if dt.get("url"):
                        has_image = True
                        has_media = True
                    elif dt.get("summary"):
                        text_parts.append(str(dt.get("summary")))
            elif st in ("record", "file"):
                has_media = True
    elif isinstance(msg, str):
        text_parts.append(msg)
        if BOT_QQ_ID and f"[CQ:at,qq={BOT_QQ_ID}]" in msg:
            mentioned_bot = True
        elif "[CQ:at,qq=" in msg and "[CQ:at,qq=all]" not in msg:
            mentioned_other = True

    plain = re.sub(r"\[CQ:[^\]]+\]", "", "".join(text_parts)).strip()
    res["plain_text"] = plain
    low = plain.lower()

    # cc-connect's parseMessage ignores messages with empty text and no image/file/record.
    # For a bare @bot or reply-to-bot with no text, flag `bare_at_or_reply` so ws-guard
    # injects a tiny cue text before forwarding to cc-connect instead of silently dropping it!
    if not plain and not has_media:
        if mentioned_bot or replied_to_bot:
            res["bare_at_or_reply"] = True
        else:
            res["ignore"] = True
            return res

    direct_name = any(n in low for n in DIRECT_CALL_NAMES)
    soft_cue = (
        _plugin_enabled("soft_call_wakeup")
        and (not direct_name)
        and any(c in low for c in SOFT_CALL_CUES)
    )
    is_admin_sender = bool(uid and uid in ADMIN_QQ_IDS)
    is_admin_cmd = is_admin_sender and plain.startswith("/")
    admin_always = bool(ADMIN_GROUP_ALWAYS_REPLY and is_admin_sender)

    res["mentioned_other_only"] = bool(
        mentioned_other and not mentioned_bot and not replied_to_bot and not direct_name
    )
    res["priority"] = bool(
        mentioned_bot or replied_to_bot or direct_name or is_admin_cmd or admin_always
    )
    res["soft_call"] = bool(soft_cue)

    low_signal_text = signal_filter.is_low_signal_text(plain)
    if has_image and low_signal_text:
        res["image_only"] = True
        res["image_fps"] = image_fingerprints(msg)

    # Drop purely media/empty noise (?, …, emoji, 哈哈哈) when not directly calling us
    if not res["priority"] and not res["soft_call"]:
        if res["mentioned_other_only"]:
            res["ignore"] = True
        elif low_signal_text and not has_image:
            res["ignore"] = True

    return res


def is_bot_sender(obj: dict) -> bool:
    """Our own account, or a bot on the ignore lists (they never join a repeat chain)."""
    uid = str(obj.get("user_id", ""))
    sender = obj.get("sender") or {}
    name = (sender.get("card") or sender.get("nickname") or uid).strip().lower()
    return bool(
        (BOT_QQ_ID and uid == BOT_QQ_ID) or uid in IGNORED_BOT_QQ_IDS or name in IGNORED_BOT_NAMES
    )


def outbound_group_key(action, params: dict) -> str:
    """g:<id> for a group send, else ""."""
    gid = str(params.get("group_id") or "").strip()
    if not gid:
        return ""
    if action == "send_group_msg" or params.get("message_type") == "group" or not params.get("user_id"):
        return f"g:{gid}"
    return ""


class GuardBridge:
    def __init__(self):
        self.client_ws = None
        self.upstream_ws = None
        # Track recent bot message IDs so we detect replies to bot
        self.bot_msg_ids = collections.deque(maxlen=400)
        self.bot_msg_id_set = set()
        # Track echo -> (chat_key, sent_ts) for capturing bot's sent message_ids and
        # syncing busy-gate release with actual NapCat send completion
        self.pending_send_echoes = {}
        # Track echo -> (chat_key, text, reply_to_id, sent_ts) to archive bot replies
        # with their real OneBot message_id once NapCat confirms delivery
        self.pending_outbound_archive = {}
        self.active_send_counts = collections.defaultdict(int)
        # echo -> (original plain send request, sent_ts) for long replies rewritten
        # into a forward card; resent as-is if NapCat rejects the card
        self.forward_fallbacks = {}

        # Per-chat busy state: chat_key -> started_ts
        self.busy_chats = {}
        # Active turn actor role per chat_key ("admin" | "member" | "autonomous")
        self.active_turn_role = {}
        # Priority queues: chat_key -> deque[(raw_json_str, actor_role)]
        self.priority_queues = collections.defaultdict(lambda: collections.deque(maxlen=10))
        self.dm_retry_tasks = {}
        self.burst_deadlines = {}
        self.dm_pace_tasks = {}
        self.burst_chats = set()
        self.disconnected_at = None
        # Latest coalesced ambient message per group: chat_key -> raw_json_str
        self.latest_ambient = {}
        # Ambient (lurking) pacing: gap + NO_REPLY back-off + hourly cap + image budget
        self.ambient_gate = AmbientGate(
            active_conv_secs=ACTIVE_CONV_WINDOW_SECS,
            active_conv_unlimited=ACTIVE_CONV_UNLIMITED,
        )
        # Track when an admin was last seen chatting in each group (boosts liveliness when present)
        self.admin_last_seen_in_group = {}
        # Delayed release tasks
        self.release_tasks = {}
        # Group pacing (4-5.5s debounce/coalesce) & rolling 60s/3600s hard caps + deferred batch buffer
        self.group_dispatch_timestamps = collections.deque()
        self.group_dispatch_hour_timestamps = collections.deque()
        self.pending_group_paced = {}
        self.group_pace_tasks = {}
        self.deferred_group_msgs = collections.defaultdict(lambda: collections.deque(maxlen=25))
        self.group_defer_tasks = {}
        # DM chats whose current turn is blocked on a permission prompt:
        # chat_key -> prompt_ts. The next message from that chat skips the gate.
        self.awaiting_permission = {}
        # Repeat chain per group:
        # chat_key -> {key, segs, count, users, last_ts, offered_ts, followed_ts}
        self.repeat_chains = {}
        # The chain last handed to the model per group (its FOLLOW_REPEAT answer
        # may arrive after the chat has moved on)
        self.repeat_offers = {}
        self.last_repeat_offer = {}
        # Fire-and-forget background tasks (kept referenced until completion)
        self._bg_tasks = set()

    async def _send_split_followups(
        self,
        chat_key: str,
        group_id: str,
        user_id: str,
        is_dm: bool,
        texts: list[str],
    ):
        """Send bubble #2..N sequentially with natural typing delay (0 extra LLM/quota cost)."""
        endpoint = "/send_private_msg" if is_dm else "/send_group_msg"
        try:
            for chunk in texts:
                # Follow-ups use HTTP directly, bypassing handle_client_message.
                if onebot_common.is_agy_network_notice(chunk):
                    continue
                lo = max(0.2, float(SPLIT_DELAY_MIN_SECS))
                hi = max(lo, float(SPLIT_DELAY_MAX_SECS))
                # Slightly longer pause for longer bubbles, capped nicely
                base_delay = lo if hi <= lo else random.uniform(lo, hi)
                extra = min(0.8, len(chunk) * 0.025)
                await asyncio.sleep(base_delay + extra)
                payload = (
                    {"user_id": int(user_id), "message": chunk}
                    if is_dm and user_id.isdigit()
                    else (
                        {"group_id": int(group_id), "message": chunk}
                        if (not is_dm) and group_id.isdigit()
                        else None
                    )
                )
                if not payload:
                    return
                try:
                    ok, data, err = await asyncio.to_thread(
                        _napcat_http_post, endpoint, payload, 6.0
                    )
                    if ok and isinstance(data, dict) and data.get("message_id"):
                        self.remember_bot_msg_id(str(data["message_id"]))
                    elif not ok:
                        log(f"Split bubble send failed ({chat_key}): {err}")
                        return
                except Exception as exc:
                    log(f"Split bubble send error ({chat_key}): {exc}")
                    return
        finally:
            if chat_key and self.active_send_counts.get(chat_key, 0) > 0:
                self.active_send_counts[chat_key] -= 1

    def _spawn_bg(self, coro):
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _on_group_request(self, obj: dict):
        if group_requests is None:
            return
        gid = str(obj.get("group_id") or "").strip()
        uid = str(obj.get("user_id") or "").strip()
        sub_type = str(obj.get("sub_type") or "add").strip()
        try:
            res = await asyncio.to_thread(
                group_requests.handle_ws_request_event,
                obj,
                napcat_call=_napcat_http_post,
                admin_qq_ids=ADMIN_QQ_IDS,
            )
            if isinstance(res, dict):
                req_obj = res.get("request") if isinstance(res.get("request"), dict) else {}
                eval_obj = res.get("evaluation") if isinstance(res.get("evaluation"), dict) else {}
                dec_obj = res.get("decision") if isinstance(res.get("decision"), dict) else {}
                status = (
                    req_obj.get("status")
                    or eval_obj.get("action")
                    or ("handled" if res.get("handled") else "pending")
                )
                detail = dec_obj.get("error") or eval_obj.get("reason") or ""
                suffix = f" ({detail})" if detail else ""
                log(f"Group join request g:{gid} u:{uid} ({sub_type}) -> {status}{suffix}")
            else:
                log(f"Group join request g:{gid} u:{uid} ({sub_type}) -> processed")
        except Exception as exc:
            log(f"Group join request g:{gid} u:{uid} ({sub_type}) error: {exc}")

    async def _on_group_increase_notice(self, obj: dict):
        if group_requests is None:
            return
        gid = str(obj.get("group_id") or "").strip()
        uid = str(obj.get("user_id") or "").strip()
        op = str(obj.get("operator_id") or "").strip()
        if not gid or not uid:
            return
        try:
            updated = await asyncio.to_thread(
                group_requests.mark_external_group_increase,
                gid,
                uid,
                operator_id=op,
            )
            if updated:
                log(
                    f"Group increase notice g:{gid} u:{uid} (op:{op or '?'}) "
                    f"-> marked {updated} pending request(s)"
                )
        except Exception as exc:
            log(f"Group increase notice g:{gid} u:{uid} error: {exc}")

    def remember_bot_msg_id(self, mid):
        mid_s = str(mid or "").strip()
        if not mid_s or mid_s == "0" or mid_s in self.bot_msg_id_set:
            return
        if len(self.bot_msg_ids) == self.bot_msg_ids.maxlen:
            old = self.bot_msg_ids.popleft()
            self.bot_msg_id_set.discard(old)
        self.bot_msg_ids.append(mid_s)
        self.bot_msg_id_set.add(mid_s)

    def _prune_stale_send_echoes(self, max_age=25.0):
        cutoff = time.time() - max_age
        stale = [k for k, (_, ts) in self.pending_send_echoes.items() if ts < cutoff]
        for k in stale:
            chat_key, _ = self.pending_send_echoes.pop(k)
            if chat_key and self.active_send_counts.get(chat_key, 0) > 0:
                self.active_send_counts[chat_key] -= 1
            self.pending_outbound_archive.pop(k, None)
        stale_arch = [k for k, item in self.pending_outbound_archive.items() if item[3] < cutoff]
        for k in stale_arch:
            self.pending_outbound_archive.pop(k, None)

    def is_chat_busy(self, chat_key: str) -> bool:
        ts = self.busy_chats.get(chat_key)
        if ts is None:
            return False
        ttl = DM_BUSY_TTL_SECS if chat_key.startswith("dm:") else BUSY_TTL_SECS
        if time.time() - ts > ttl:
            self.busy_chats.pop(chat_key, None)
            return False
        return True

    def _cleanup_send_echo(self, echo):
        if echo is None:
            return None
        ekey = str(echo)
        entry = self.pending_send_echoes.pop(ekey, None)
        if entry is not None:
            send_chat_key, _ = entry
            if send_chat_key and self.active_send_counts.get(send_chat_key, 0) > 0:
                self.active_send_counts[send_chat_key] -= 1
        self.pending_outbound_archive.pop(ekey, None)
        return entry

    def mark_chat_busy(self, chat_key: str, actor_role: str = "member"):
        prev_rel = self.release_tasks.pop(chat_key, None)
        if prev_rel and not prev_rel.done() and prev_rel is not asyncio.current_task():
            prev_rel.cancel()
        self.burst_chats.discard(chat_key)
        self.busy_chats[chat_key] = time.time()
        self.active_turn_role[chat_key] = actor_role
        # A new turn starts: any prompt left from an earlier turn is stale
        self.awaiting_permission.pop(chat_key, None)

    def track_repeat(self, chat_key: str, obj: dict, info: dict) -> str:
        """Update the group's repeat chain with this human message.

        Returns "offer" when the model should now decide whether to join the
        chain, "skip" when the message only continues a chain (it isn't
        dispatched), else "" (handle the message as usual).
        """
        if not _plugin_enabled("repeat_chain"):
            return ""
        if is_blocked_outbound({"action": "send_group_msg", "params": {"message": obj.get("message")}}):
            self.repeat_chains.pop(chat_key, None)
            info["repeat_key"] = None
            return ""
        sig = repeat_chain.signature(obj.get("message"))
        info["repeat_key"] = sig[0] if sig else None
        now = time.time()
        chain = self.repeat_chains.get(chat_key)
        if sig and chain and chain["key"] == sig[0] and now - chain["last_ts"] <= repeat_chain.WINDOW_SECS:
            chain["count"] += 1
            chain["users"].add(info["user_id"])
            chain["last_ts"] = now
        else:
            chain = {
                "key": sig[0] if sig else None,
                "segs": sig[1] if sig else None,
                "count": 1,
                "users": {info["user_id"]},
                "last_ts": now,
                "offered_ts": 0.0,
                "followed_ts": 0.0,
            }
            self.repeat_chains[chat_key] = chain
        if not chain["key"] or chain["count"] < 2 or info["priority"] or info["soft_call"]:
            return ""
        if info["ignore"]:
            # e.g. a bare QQ face: cc-connect drops it without a turn, so it can't
            # be offered to the model (the group would stay busy until the TTL)
            return ""
        if chain["offered_ts"] or chain["followed_ts"]:
            return "skip"
        if chain["count"] < repeat_chain.MIN_COUNT or len(chain["users"]) < 2:
            return "skip"
        if now - self.last_repeat_offer.get(chat_key, 0.0) < repeat_chain.COOLDOWN_SECS:
            return "skip"
        chain["offered_ts"] = now
        self.last_repeat_offer[chat_key] = now
        self.repeat_offers[chat_key] = chain
        return "offer"

    def take_follow_token(self, chat_key: str):
        """Segments to send for the model's FOLLOW_REPEAT answer, or None to drop it."""
        chain = self.repeat_offers.get(chat_key) if chat_key else None
        if not chain or chain["followed_ts"] or time.time() - chain["offered_ts"] > 300.0:
            return None
        chain["followed_ts"] = time.time()
        return chain["segs"]

    def outbound_repeats_chain(self, chat_key: str, params: dict) -> bool:
        """True if a model reply would say again what the bot already repeated.

        The first time a reply matches the current chain it is let through and
        the chain counts as followed, so the bot never joins the same chain twice.
        """
        chain = self.repeat_chains.get(chat_key)
        if not chain or not chain["key"]:
            return False
        sig = repeat_chain.signature(params.get("message"))
        if not sig or sig[0] != chain["key"]:
            return False
        if not chain["followed_ts"]:
            chain["followed_ts"] = time.time()
            return False
        return True

    async def ack_dropped_send(self, echo):
        if self.client_ws and not self.client_ws.closed:
            ack = {"status": "ok", "retcode": 0, "data": {"message_id": 0}}
            if echo is not None:
                ack["echo"] = echo
            await self.client_ws.send_text(json.dumps(ack, ensure_ascii=False))

    def is_admin_active_in_group(self, chat_key: str) -> bool:
        if ADMIN_PRESENCE_WINDOW_SECS <= 0:
            return False
        ts = float(self.admin_last_seen_in_group.get(chat_key) or 0.0)
        return ts > 0.0 and (time.time() - ts) <= ADMIN_PRESENCE_WINDOW_SECS

    def ambient_allow(self, chat_key: str, info, commit: bool = True) -> bool:
        """Single gate for every unaddressed (lurking) dispatch path."""
        info = info or {}
        admin_here = self.is_admin_active_in_group(chat_key)
        ok, reason = self.ambient_gate.allow(
            chat_key,
            time.time(),
            image_only=bool(info.get("image_only")),
            fingerprints=info.get("image_fps") or (),
            admin_present=admin_here,
            commit=commit,
            talkativeness=BOT_TALKATIVENESS,
        )
        if not ok and reason.startswith("image"):
            log(f"Skipped unaddressed picture in {chat_key} ({reason})")
        return ok

    @staticmethod
    def record_skipped(info: dict):
        """Record a message that will never reach the wrapper into user memory.

        Messages that ARE dispatched are recorded by agy-acp-wrapper.py, so this
        is only called for dropped / superseded ones (no double recording).
        Offloaded to a bounded background worker thread so SQLite write locks
        never freeze the asyncio OneBot WebSocket event loop.
        """
        if not info or not info.get("plain_text"):
            return
        extraction_on = _plugin_enabled("memory_extraction")
        if not (
            extraction_on
            or _plugin_enabled("memory_continuity")
            or _plugin_enabled("memory_recall")
        ):
            return
        payload = {
            "group_id": str(info.get("group_id") or ""),
            "plain_text": str(info.get("plain_text") or ""),
            "user_id": str(info.get("user_id") or ""),
            "sender_name": str(info.get("sender_name") or ""),
            "auto_consolidate": bool(extraction_on),
        }
        _ensure_skipped_memory_worker()
        try:
            _SKIPPED_MEM_QUEUE.put_nowait(payload)
        except queue.Full:
            try:
                _SKIPPED_MEM_QUEUE.get_nowait()
                _SKIPPED_MEM_QUEUE.task_done()
            except queue.Empty:
                pass
            try:
                _SKIPPED_MEM_QUEUE.put_nowait(payload)
            except queue.Full:
                log("Skipped-memory queue full; dropped message")

    def _next_group_pace_delay(self) -> float:
        lo = max(0.0, float(GROUP_PACE_MIN_SECS))
        hi = max(lo, float(GROUP_PACE_MAX_SECS))
        if hi <= 0.0:
            return 0.0
        return lo if hi <= lo else random.uniform(lo, hi)

    def group_rate_status(self, chat_key: str) -> tuple[bool, float, str]:
        """Check rolling per-minute (8/min) and per-hour (50/hr) caps across all groups.

        Returns ``(allowed, wait_secs_until_next_slot, reason)``.
        """
        now = time.monotonic()
        cutoff_min = now - 60.0
        while self.group_dispatch_timestamps and self.group_dispatch_timestamps[0] < cutoff_min:
            self.group_dispatch_timestamps.popleft()
        cutoff_hr = now - 3600.0
        while self.group_dispatch_hour_timestamps and self.group_dispatch_hour_timestamps[0] < cutoff_hr:
            self.group_dispatch_hour_timestamps.popleft()

        wait_secs = 0.0
        reasons = []
        min_lim = int(GROUP_MAX_PER_MIN)
        hr_lim = int(GROUP_MAX_PER_HOUR)

        if min_lim > 0 and len(self.group_dispatch_timestamps) >= min_lim:
            w = 60.0 - (now - self.group_dispatch_timestamps[0])
            wait_secs = max(wait_secs, w)
            reasons.append(f"{min_lim}/min")
        if hr_lim > 0 and len(self.group_dispatch_hour_timestamps) >= hr_lim:
            w = 3600.0 - (now - self.group_dispatch_hour_timestamps[0])
            wait_secs = max(wait_secs, w)
            reasons.append(f"{hr_lim}/hr")

        if reasons:
            return False, max(1.0, wait_secs), " & ".join(reasons)
        return True, 0.0, ""

    def group_rate_allow(self, chat_key: str) -> bool:
        ok, _, _ = self.group_rate_status(chat_key)
        return ok

    def _is_admin_rate_exempt(self, role: str, is_priority: bool, info=None) -> bool:
        """Owner/admin explicit @/reply/name-call (or admin-always priority) bypasses global group rate caps."""
        if not is_priority:
            return False
        if role == "admin":
            return True
        if isinstance(info, dict):
            uid = str(info.get("user_id") or "").strip()
            if uid and uid in ADMIN_QQ_IDS:
                return True
        return False

    def group_rate_record(self):
        now = time.monotonic()
        cutoff_min = now - 60.0
        while self.group_dispatch_timestamps and self.group_dispatch_timestamps[0] < cutoff_min:
            self.group_dispatch_timestamps.popleft()
        cutoff_hr = now - 3600.0
        while self.group_dispatch_hour_timestamps and self.group_dispatch_hour_timestamps[0] < cutoff_hr:
            self.group_dispatch_hour_timestamps.popleft()
        self.group_dispatch_timestamps.append(now)
        self.group_dispatch_hour_timestamps.append(now)
        return now

    def _build_deferred_batch_raw(self, items: list) -> tuple[str, str]:
        """Combine deferred group messages into ONE bundled OneBot v11 event for the AI."""
        last_raw, last_role, _, _, _ = items[-1]
        lines = []
        any_priority = False
        for raw_i, _, is_prio, info_i, _ in items:
            if is_prio:
                any_priority = True
            info_d = info_i if isinstance(info_i, dict) else {}
            mid = str(info_d.get("message_id") or "").strip()
            if not mid and raw_i:
                try:
                    raw_obj = json.loads(raw_i)
                    if isinstance(raw_obj, dict):
                        mid = str(raw_obj.get("message_id") or "").strip()
                except Exception:
                    pass
            uid = str(info_d.get("user_id") or "").strip()
            sname = str(info_d.get("sender_name") or uid or "群友").strip()
            txt = str(info_d.get("plain_text") or "").replace("\r", " ").replace("\n", " ").strip()
            if not txt:
                txt = "[图片/表情包]"
            if len(txt) > 180:
                txt = txt[:180] + "…"
            who = f"{sname}({uid})" if uid and uid != sname else sname
            tag = " [@了你]" if is_prio else ""
            mid_prefix = f"[#{mid}] " if mid else ""
            lines.append(f"- {mid_prefix}{who}{tag}: {txt}")

        header = (
            f"[限流积压汇总] 刚才限流期间共攒下 {len(lines)} 条群消息"
            "（现已恢复会话，如需回复请挑其中具体某一条做 1 对 1 引用回复，不要做大总结；不需要就只输出 NO_REPLY）："
        )
        bundled_text = header + "\n" + "\n".join(lines)
        try:
            obj = json.loads(last_raw)
            if isinstance(obj, dict):
                obj = dict(obj)
                obj["message"] = [{"type": "text", "data": {"text": bundled_text}}]
                obj["raw_message"] = bundled_text
                role = last_role if any_priority else "autonomous"
                return json.dumps(obj, ensure_ascii=False), role
        except Exception:
            pass
        return last_raw, last_role

    async def _send_group_dispatch(self, chat_key, item=None, *, admin_exempt=False):
        """Commit the deferred snapshot after the socket write completes."""
        dq = self.deferred_group_msgs[chat_key]
        merge = not admin_exempt or self.group_rate_allow(chat_key)
        pending = list(dq) if merge else []
        if item is None or pending:
            batch = pending + ([item] if item is not None else [])
            raw, role = self._build_deferred_batch_raw(batch)
        else:
            raw, role = item[:2]

        # Reserve before awaiting so simultaneous groups respect the same rate cap.
        slot = None if admin_exempt else self.group_rate_record()
        self.mark_chat_busy(chat_key, actor_role=role)
        if item and item[3] and item[3].get("_burst_count", 1) > 1:
            self.burst_chats.add(chat_key)
        sent = False
        try:
            await self.client_ws.send_text(raw)
            sent = True
        except Exception as exc:
            log(f"Group dispatch failed in {chat_key}; queued for retry: {exc}")
        finally:
            if not sent:
                if item is not None:
                    dq.append(item)
                for window in (self.group_dispatch_timestamps, self.group_dispatch_hour_timestamps):
                    if slot is not None and slot in window:
                        window.remove(slot)
                self.busy_chats.pop(chat_key, None)
                self.active_turn_role.pop(chat_key, None)
                self._schedule_deferred_flush(chat_key, 3.0)
        if sent:
            # A full deque may have evicted some old entries during the write.
            for entry in pending:
                if dq and dq[0] is entry:
                    dq.popleft()
        return sent

    def _merge_queued_dm_items(self, chat_key: str, items: list) -> tuple[str, str]:
        """Coalesce multiple queued DM messages received while busy into one OneBot v11 event."""
        norm = []
        for it in items:
            if isinstance(it, tuple):
                norm.append((it[0], it[1] if len(it) > 1 else "member"))
            else:
                norm.append((it, "member"))
        if len(norm) == 1:
            return norm[0]

        parsed = []
        for raw_i, role_i in norm:
            try:
                obj = json.loads(raw_i)
                if isinstance(obj, dict):
                    parsed.append((obj, role_i))
            except Exception:
                continue
        if len(parsed) < 2:
            return norm[-1]

        base = dict(parsed[-1][0])
        merged_segs = []
        raw_parts = []
        any_admin = False

        for ev, role_i in parsed:
            if role_i == "admin":
                any_admin = True
            segs = []
            msg_val = ev.get("message")
            if isinstance(msg_val, list):
                segs = [dict(s) for s in msg_val if isinstance(s, dict)]
            elif isinstance(msg_val, str) and msg_val.strip():
                segs = [{"type": "text", "data": {"text": msg_val}}]
            elif isinstance(ev.get("raw_message"), str) and ev.get("raw_message").strip():
                segs = [{"type": "text", "data": {"text": ev["raw_message"]}}]

            if segs:
                if merged_segs:
                    if (
                        merged_segs[-1].get("type") == "text"
                        and segs[0].get("type") == "text"
                    ):
                        prev_txt = str((merged_segs[-1].get("data") or {}).get("text") or "")
                        cur_txt = str((segs[0].get("data") or {}).get("text") or "")
                        merged_segs[-1]["data"] = dict(merged_segs[-1].get("data") or {}, text=f"{prev_txt}\n{cur_txt}")
                        segs = segs[1:]
                    elif merged_segs[-1].get("type") == "text":
                        prev_txt = str((merged_segs[-1].get("data") or {}).get("text") or "")
                        merged_segs[-1]["data"] = dict(merged_segs[-1].get("data") or {}, text=f"{prev_txt}\n")
                    else:
                        merged_segs.append({"type": "text", "data": {"text": "\n"}})
                merged_segs.extend(segs)

            rm = str(ev.get("raw_message") or "").strip()
            if rm:
                raw_parts.append(rm)

        if merged_segs:
            base["message"] = merged_segs
        if raw_parts:
            base["raw_message"] = "\n".join(raw_parts)
        final_role = "admin" if any_admin else parsed[-1][1]
        log(f"Coalesced {len(items)} messages into 1 turn in {chat_key}")
        return json.dumps(base, ensure_ascii=False), final_role

    def defer_group_message(
        self,
        chat_key: str,
        raw: str,
        role: str,
        is_priority: bool,
        info: dict,
        wait_secs: float,
        reason: str,
    ):
        """Hold rate-limited group message in per-group buffer and schedule bundled flush on next open slot."""
        self.record_skipped(info)
        dq = self.deferred_group_msgs[chat_key]
        dq.append((raw, role, is_priority, info, time.time()))
        log(
            f"Group rate limit reached ({reason}); deferred msg in {chat_key} "
            f"(buffered={len(dq)}, retry in ~{wait_secs:.0f}s)"
        )
        self._schedule_deferred_flush(chat_key, max(1.0, float(wait_secs) + 0.5))

    def _schedule_deferred_flush(self, chat_key, delay):
        existing_task = self.group_defer_tasks.get(chat_key)
        if existing_task is None or existing_task.done():
            self.group_defer_tasks[chat_key] = asyncio.create_task(
                self._run_deferred_flush(chat_key, delay)
            )

    async def _run_deferred_flush(self, chat_key: str, delay: float):
        try:
            await asyncio.sleep(delay)
            while True:
                if not self.client_ws or self.client_ws.closed:
                    return
                dq = self.deferred_group_msgs.get(chat_key)
                if not dq:
                    return
                _maybe_reload_live_guard_flags()
                if self.is_chat_busy(chat_key):
                    await asyncio.sleep(3.0)
                    continue
                allowed, wait_secs, _ = self.group_rate_status(chat_key)
                if not allowed:
                    await asyncio.sleep(max(1.0, wait_secs + 0.5))
                    continue

                if not await self._send_group_dispatch(chat_key):
                    await asyncio.sleep(3.0)
        except asyncio.CancelledError:
            return
        finally:
            cur = self.group_defer_tasks.get(chat_key)
            if cur is asyncio.current_task():
                self.group_defer_tasks.pop(chat_key, None)

    def _extend_burst(self, key):
        now = time.monotonic()
        start, _ = self.burst_deadlines.get(key, (now, now))
        self.burst_deadlines[key] = (start, min(start + max(9.0, BURST_WAIT), now + BURST_WAIT))

    async def _wait_burst(self, key):
        while key in self.burst_deadlines:
            left = self.burst_deadlines[key][1] - time.monotonic()
            if left <= 0:
                self.burst_deadlines.pop(key, None)
                return
            await asyncio.sleep(left)

    async def _flush_dm_burst(self, key):
        try:
            await self._wait_burst(key)
            # A bubble arriving during the socket write needs a new timer.
            self.dm_pace_tasks.pop(key, None)
            await self.drain_next(key)
        finally:
            if self.dm_pace_tasks.get(key) is asyncio.current_task():
                self.dm_pace_tasks.pop(key, None)

    def _queue_dm(self, key, raw, role):
        self.priority_queues[key].append((raw, role))
        self._extend_burst(key)
        if key not in self.dm_pace_tasks:
            self.dm_pace_tasks[key] = asyncio.create_task(self._flush_dm_burst(key))

    def _append_group_burst(self, key, raw, role, info):
        # Keep the last event's id for the quote and retain the first @/reply.
        # Do not combine different senders, repeat offers or unrelated conversations.
        pending = self.pending_group_paced.get(key)
        pq = self.priority_queues.get(key)
        if pending:
            prev_raw, prev_role, priority, soft, prev = pending
        elif pq and len(pq[-1]) == 4:
            prev_raw, prev_role, soft, prev = pq[-1]
            priority = not soft
        else:
            return False
        if (not BURST_WAIT or not prev or not prev.get("user_id")
                or prev["user_id"] != info.get("user_id") or info.get("mentioned_other_only")
                or prev.get("_burst_count", 1) >= 10 or prev.get("_repeat_offer")
                or time.monotonic() - prev.get("_burst_started", 0) > max(9.0, BURST_WAIT)):
            return False
        if info.get("message_id") and info["message_id"] == prev.get("message_id"):
            return True
        priority = priority or info.get("priority", False)
        soft = not priority and (soft or info.get("soft_call", False))
        merged, _ = self._merge_queued_dm_items(key, [(prev_raw, prev_role), (raw, role)])
        combined = dict(info, priority=priority, soft_call=soft,
                        _burst_started=prev["_burst_started"], _burst_count=prev.get("_burst_count", 1) + 1,
                        plain_text=(prev.get("plain_text", "") + "\n" + info.get("plain_text", "")).strip())
        role = role if priority or soft else "autonomous"
        if pending:
            self.pending_group_paced[key] = (merged, role, priority, soft, combined)
            self._extend_burst(key)
        else:
            pq[-1] = (merged, role, soft, combined)
        return True

    def _enqueue_group_priority(self, chat_key: str, item, info: dict | None = None):
        if info is not None:
            info.setdefault("_burst_started", time.monotonic())
        pq = self.priority_queues[chat_key]
        # Keep group priority queue compact (max 2) so spam bursts don't pile up
        while len(pq) >= 2:
            dropped = pq.popleft()
            if isinstance(dropped, tuple) and len(dropped) >= 4 and isinstance(dropped[3], dict):
                self.record_skipped(dropped[3])
        pq.append(item)

    async def schedule_group_paced_dispatch(
        self,
        chat_key: str,
        raw: str,
        role: str,
        is_priority: bool,
        is_soft: bool,
        info: dict,
    ):
        """Delay & coalesce group messages by 4~5.5s before waking AI; defer to batch when rate-limited."""
        admin_exempt = self._is_admin_rate_exempt(role, is_priority, info)
        if not admin_exempt:
            allowed, wait_secs, reason = self.group_rate_status(chat_key)
            if not allowed:
                self.defer_group_message(chat_key, raw, role, is_priority, info, wait_secs, reason)
                return

        delay = 0.0 if (admin_exempt and not self.group_rate_allow(chat_key)) else self._next_group_pace_delay()
        if delay <= 0.0:
            if self.is_chat_busy(chat_key):
                if is_priority:
                    self._enqueue_group_priority(chat_key, (raw, role, False, info), info)
                elif is_soft:
                    self._enqueue_group_priority(chat_key, (raw, role, True, info), info)
                else:
                    prev = self.latest_ambient.get(chat_key)
                    if prev:
                        self.record_skipped(prev[3])
                    self.latest_ambient[chat_key] = (raw, False, time.time(), info)
                return
            if not is_priority and not is_soft:
                if not _ambient_listen_enabled() or not self.ambient_allow(chat_key, info, commit=True):
                    self.record_skipped(info)
                    return
            item = (raw, role, is_priority, info, time.time())
            await self._send_group_dispatch(chat_key, item, admin_exempt=admin_exempt)
            return

        existing = self.pending_group_paced.get(chat_key)
        task = self.group_pace_tasks.get(chat_key)
        if existing is not None and task is not None and not task.done():
            ex_priority = bool(existing[2])
            ex_admin_exempt = self._is_admin_rate_exempt(
                existing[1], ex_priority, existing[4] if isinstance(existing[4], dict) else None
            )
            if (ex_admin_exempt and not admin_exempt) or (ex_priority and not is_priority):
                # Never let ambient/member chatter overwrite a pending admin or @/reply/name call
                self.record_skipped(info)
                return
            # Coalesce burst into the latest message (saving LLM calls!)
            if isinstance(existing[4], dict):
                self.record_skipped(existing[4])
            self.pending_group_paced[chat_key] = (raw, role, is_priority, is_soft, info)
            return

        self.pending_group_paced[chat_key] = (raw, role, is_priority, is_soft, info)
        info.setdefault("_burst_started", time.monotonic())
        self._extend_burst(chat_key)
        self.group_pace_tasks[chat_key] = asyncio.create_task(
            self._run_group_paced_dispatch(chat_key, delay)
        )

    async def _run_group_paced_dispatch(self, chat_key: str, delay: float):
        try:
            await asyncio.sleep(delay)
            await self._wait_burst(chat_key)
            if not self.client_ws or self.client_ws.closed:
                return  # Reconnection will re-arm the timer.
            pending = self.pending_group_paced.pop(chat_key, None)
            if not pending:
                return
            raw, role, is_priority, is_soft, info = pending
            _maybe_reload_live_guard_flags()

            if self.is_chat_busy(chat_key):
                if is_priority:
                    self._enqueue_group_priority(chat_key, (raw, role, False, info), info)
                elif is_soft:
                    self._enqueue_group_priority(chat_key, (raw, role, True, info), info)
                else:
                    prev = self.latest_ambient.get(chat_key)
                    if prev:
                        self.record_skipped(prev[3])
                    self.latest_ambient[chat_key] = (raw, False, time.time(), info)
                return

            admin_exempt = self._is_admin_rate_exempt(role, is_priority, info)
            rate_ok_now = self.group_rate_allow(chat_key)
            if not admin_exempt and not rate_ok_now:
                allowed, wait_secs, reason = self.group_rate_status(chat_key)
                if not allowed:
                    self.defer_group_message(chat_key, raw, role, is_priority, info, wait_secs, reason)
                    return

            if not is_priority and not is_soft:
                if not _ambient_listen_enabled() or not self.ambient_allow(chat_key, info):
                    self.record_skipped(info)
                    return

            item = (raw, role, is_priority, info, time.time())
            await self._send_group_dispatch(chat_key, item, admin_exempt=admin_exempt)
        except asyncio.CancelledError:
            return
        finally:
            cur = self.group_pace_tasks.get(chat_key)
            if cur is asyncio.current_task():
                self.group_pace_tasks.pop(chat_key, None)

    def schedule_chat_release(self, chat_key: str, silent: bool = False):
        prev = self.release_tasks.get(chat_key)
        if prev and not prev.done():
            prev.cancel()
        self.release_tasks[chat_key] = asyncio.create_task(
            self._release_after_delay(chat_key, silent=silent)
        )

    async def _release_after_delay(self, chat_key: str, silent: bool = False):
        try:
            if silent:
                await asyncio.sleep(SILENT_DONE_DELAY_SECS)
            else:
                # Give cc-connect a brief moment to emit send_group_msg / send_private_msg
                await asyncio.sleep(0.25)
                deadline = time.monotonic() + SEND_ECHO_WAIT_CAP_SECS
                while time.monotonic() < deadline:
                    self._prune_stale_send_echoes()
                    while (
                        self.active_send_counts.get(chat_key, 0) > 0
                        and time.monotonic() < deadline
                    ):
                        await asyncio.sleep(0.05)
                    # Settle window so multi-chunk replies and cc-connect session.Unlock finish
                    await asyncio.sleep(POST_SEND_SETTLE_SECS)
                    if self.active_send_counts.get(chat_key, 0) == 0:
                        break
                # Pace consecutive group replies by 4~5.5s so busy groups don't fire back-to-back
                if chat_key.startswith("g:"):
                    pace_gap = self._next_group_pace_delay()
                    if pace_gap > 0.0:
                        await asyncio.sleep(pace_gap)
            self.busy_chats.pop(chat_key, None)
            self.active_turn_role.pop(chat_key, None)
            self.burst_chats.discard(chat_key)
            self.awaiting_permission.pop(chat_key, None)
            await self.drain_next(chat_key)
        except asyncio.CancelledError:
            pass

    def _retry_dm(self, chat_key):
        async def retry():
            await asyncio.sleep(3)
            self.dm_retry_tasks.pop(chat_key, None)
            await self.drain_next(chat_key)

        task = self.dm_retry_tasks.get(chat_key)
        if task is None or task.done():
            self.dm_retry_tasks[chat_key] = asyncio.create_task(retry())

    async def _send_queued_dm(self, chat_key, pq):
        # Leave the snapshot in the deque until the write finishes. Other events
        # may arrive or evict old items during drain(), so commit by identity.
        snapshot = list(pq)
        raw, role = self._merge_queued_dm_items(chat_key, snapshot)
        self.mark_chat_busy(chat_key, actor_role=role)
        if len(snapshot) > 1:
            self.burst_chats.add(chat_key)
        try:
            await self.client_ws.send_text(raw)
        except (Exception, asyncio.CancelledError) as exc:
            self.busy_chats.pop(chat_key, None)
            self.active_turn_role.pop(chat_key, None)
            if isinstance(exc, asyncio.CancelledError):
                raise
            log(f"DM dispatch failed in {chat_key}, queued for retry: {type(exc).__name__}")
            if self.client_ws and not self.client_ws.closed:
                self._retry_dm(chat_key)
            return
        for item in snapshot:
            if pq and pq[0] is item:
                pq.popleft()

    async def drain_next(self, chat_key: str):
        if not self.client_ws or self.client_ws.closed:
            return
        if self.is_chat_busy(chat_key):
            return

        # 1. Priority queue first (explicit @bot / reply / name call / DM)
        pq = self.priority_queues.get(chat_key)
        if chat_key.startswith("dm:") and pq:
            if chat_key in self.burst_deadlines:
                return  # The active debounce task drains after the last bubble.
            await self._send_queued_dm(chat_key, pq)
            return
        while pq:
            item = pq.popleft()
            is_soft_queued = False
            soft_info = None
            if isinstance(item, tuple):
                if len(item) >= 4:
                    raw, role, is_soft_queued, soft_info = (
                        item[0],
                        item[1],
                        bool(item[2]),
                        item[3],
                    )
                else:
                    raw, role = item[0], item[1]
            else:
                raw, role = item, "member"
            if is_soft_queued and not _plugin_enabled("soft_call_wakeup"):
                _maybe_reload_live_guard_flags()
                if not _ambient_listen_enabled() or not self.ambient_allow(chat_key, soft_info):
                    self.record_skipped(soft_info)
                    continue
                role = "autonomous"
            if chat_key.startswith("g:"):
                _maybe_reload_live_guard_flags()
                info_dict = soft_info if isinstance(soft_info, dict) else {}
                admin_exempt = self._is_admin_rate_exempt(role, not is_soft_queued, info_dict)
                allowed, wait_secs, reason = self.group_rate_status(chat_key)
                if not allowed and not admin_exempt:
                    self.defer_group_message(
                        chat_key,
                        raw,
                        role,
                        not is_soft_queued,
                        info_dict,
                        wait_secs,
                        reason,
                    )
                    continue
                item = (raw, role, not is_soft_queued, info_dict, time.time())
                await self._send_group_dispatch(chat_key, item, admin_exempt=admin_exempt)
                return
            self.mark_chat_busy(chat_key, actor_role=role)
            try:
                await self.client_ws.send_text(raw)
            except Exception:
                self.busy_chats.pop(chat_key, None)
            return

        # 2. Otherwise latest coalesced ambient message (respecting gentle gap)
        amb = self.latest_ambient.pop(chat_key, None)
        if amb:
            _maybe_reload_live_guard_flags()
            raw, is_soft, enqueued_ts, info = amb
            if is_soft and not _plugin_enabled("soft_call_wakeup"):
                is_soft = False
            if not _ambient_listen_enabled() and not is_soft:
                self.record_skipped(info)
                return
            # Drop stale ambient messages older than 25s
            if time.time() - enqueued_ts > 25.0 and not is_soft:
                self.record_skipped(info)
                return
            if not is_soft and not self.ambient_allow(chat_key, info):
                self.record_skipped(info)
                return
            amb_role = (
                ("admin" if info.get("user_id") in ADMIN_QQ_IDS else "member")
                if is_soft
                else "autonomous"
            )
            if chat_key.startswith("g:"):
                allowed, wait_secs, reason = self.group_rate_status(chat_key)
                if not allowed:
                    self.defer_group_message(chat_key, raw, amb_role, False, info, wait_secs, reason)
                    return
                item = (raw, amb_role, False, info, time.time())
                await self._send_group_dispatch(chat_key, item)
                return
            self.mark_chat_busy(chat_key, actor_role=amb_role)
            try:
                await self.client_ws.send_text(raw)
            except Exception:
                self.busy_chats.pop(chat_key, None)

    async def handle_upstream_message(self, raw: str):
        if not self.client_ws or self.client_ws.closed:
            return
        try:
            obj = json.loads(raw)
        except Exception:
            await self.client_ws.send_text(raw)
            return

        # Capture message_id from NapCat API response to our bot's sends
        echo = obj.get("echo")
        if echo is not None and str(echo) in self.forward_fallbacks:
            original_raw, _ = self.forward_fallbacks.pop(str(echo))
            if not api_response_ok(obj) and self.upstream_ws and not self.upstream_ws.closed:
                # Forward card rejected: send the original plain message with the
                # same echo; its response is what cc-connect will get
                log(
                    f"Forward card failed (retcode={obj.get('retcode')}, "
                    f"msg={obj.get('message') or obj.get('wording')}), "
                    f"falling back to plain message (echo={echo})"
                )
                try:
                    await self.upstream_ws.send_text(original_raw)
                    return
                except Exception as e:
                    log(f"Fallback plain send failed: {e}")
                    self._cleanup_send_echo(echo)
                except BaseException:
                    self._cleanup_send_echo(echo)
                    raise
        if echo is not None and str(echo) in self.pending_send_echoes:
            send_chat_key, _ = self.pending_send_echoes.pop(str(echo))
            if send_chat_key and self.active_send_counts.get(send_chat_key, 0) > 0:
                self.active_send_counts[send_chat_key] -= 1
            data = obj.get("data")
            sent_mid = ""
            if isinstance(data, dict) and data.get("message_id"):
                sent_mid = str(data["message_id"])
                self.remember_bot_msg_id(sent_mid)
            arch = self.pending_outbound_archive.pop(str(echo), None)
            if arch and api_response_ok(obj) and _history_archive_enabled():
                arch_key, arch_text, arch_reply_id, arch_ts = arch
                chat_history.record_outbound_bot_message_async(
                    chat_key=arch_key,
                    text=arch_text,
                    message_id=sent_mid,
                    bot_qq_id=BOT_QQ_ID,
                    bot_name=FORWARD_NICKNAME,
                    reply_to_id=arch_reply_id,
                    ts=arch_ts,
                )

        post_type = obj.get("post_type")
        if post_type == "request" and obj.get("request_type") == "group" and group_requests is not None:
            self._spawn_bg(self._on_group_request(obj))
        elif post_type == "notice" and obj.get("notice_type") == "group_increase" and group_requests is not None:
            self._spawn_bg(self._on_group_increase_notice(obj))
        if post_type != "message":
            await self.client_ws.send_text(raw)
            return

        msg_type = obj.get("message_type")

        # Private DM: gate per user_id so DM never hits busy queue either
        if msg_type == "private":
            uid = str(obj.get("user_id", ""))
            if BOT_QQ_ID and uid == BOT_QQ_ID:
                return
            in_ctx = {
                "is_group": False,
                "is_dm": True,
                "sub_type": str(obj.get("sub_type") or ""),
                "group_id": "",
                "user_id": uid,
                "chat_key": f"dm:{uid}",
                "is_admin": uid in ADMIN_QQ_IDS,
                "bot_qq_id": BOT_QQ_ID,
            }
            obj, raw, should_drop = _apply_ws_inbound_hooks(obj, raw, in_ctx)
            if should_drop:
                return
            if _history_archive_enabled():
                chat_history.record_onebot_event_async(
                    obj, bot_qq_id=BOT_QQ_ID, ignored_bot_ids=IGNORED_BOT_QQ_IDS
                )
            raw = normalize_inbound_mface(obj, raw)
            plain = extract_outbound_text(obj).strip()
            msg_segs = obj.get("message")
            sticker_vision_on = _sticker_vision_enabled()
            has_media = isinstance(msg_segs, list) and any(
                isinstance(s, dict)
                and (
                    s.get("type") in ("image", "record", "file")
                    or (
                        sticker_vision_on
                        and s.get("type") == "mface"
                        and (s.get("data") or {}).get("url")
                    )
                )
                for s in msg_segs
            )
            if not plain and not has_media:
                return
            # Instant 0-Token Admin DM command for BOT_TALKATIVENESS (/发言欲望 [0-100])
            if uid in ADMIN_QQ_IDS and plain:
                _m_talk = re.match(r"^[/!！]?(?:发言欲望|说话欲望|活跃度|话痨度)(?:\s+(-?\d+))?\s*$", plain)
                if _m_talk:
                    _maybe_reload_live_guard_flags()
                    if _m_talk.group(1) is not None:
                        new_lv = _set_talkativeness_runtime(int(_m_talk.group(1)))
                        tf = compute_talkativeness_factors(new_lv)
                        reply_msg = (
                            f"✅ 已将 AI 发言欲望调整为 {new_lv}/100（{tf['tier_label']}），已实时生效！\n"
                            "参考档位：0=仅点名才回｜25=安静高冷｜50=自然均衡｜75=活泼爱接话｜95=超活跃话痨"
                        )
                    else:
                        tf = compute_talkativeness_factors(BOT_TALKATIVENESS)
                        reply_msg = (
                            f"💬 当前 AI 发言欲望：{BOT_TALKATIVENESS}/100（{tf['tier_label']}）\n"
                            "发送「/发言欲望 75」可随时实时调整（0~100，无需重启）：\n"
                            "• 0：高冷闭嘴（仅 @/点名才回）\n"
                            "• 25：安静慢热（少插嘴、省流）\n"
                            "• 50：自然均衡（默认）\n"
                            "• 75：活泼爱接话（积极接梗互动）\n"
                            "• 95：超活跃水群王"
                        )
                    threading.Thread(
                        target=_napcat_http_post,
                        args=("/send_private_msg", {"user_id": int(uid), "message": reply_msg}),
                        daemon=True,
                    ).start()
                    return
            if plain.startswith("/"):
                if uid in ADMIN_QQ_IDS:
                    cmd_word = plain.lower().split(None, 1)[0]
                    if cmd_word in ("/compact", "/compress"):
                        self.mark_chat_busy(f"dm:{uid}", actor_role="admin")
                    await self.client_ws.send_text(raw)
                    return
                obj, raw = _defang_non_admin_slash_command(obj, raw)
                plain = "／" + plain[1:]
            chat_key = f"dm:{uid}"
            dm_role = "admin" if uid in ADMIN_QQ_IDS else "member"
            if self.is_chat_busy(chat_key):
                if self.awaiting_permission.pop(chat_key, None) is not None:
                    # The turn is waiting for exactly this reply (allow / deny /
                    # allow all). Queuing it would deadlock until the busy TTL.
                    # If cc-connect doesn't take it as an answer it re-sends the
                    # hint, which re-arms awaiting_permission.
                    log(f"Permission reply from {chat_key} passed through busy gate")
                    await self.client_ws.send_text(raw)
                    return
            self._queue_dm(chat_key, raw, dm_role)
            return

        # Group message: smart pre-filter + per-group in-flight gate
        if msg_type == "group":
            _maybe_reload_live_guard_flags()
            raw_gid = str(obj.get("group_id", "")).strip()
            if GROUP_WHITELIST_ENABLED and raw_gid not in GROUP_WHITELIST_IDS:
                return
            if is_bot_sender(obj):
                return
            raw_uid = str(obj.get("user_id", "")).strip()
            in_ctx = {
                "is_group": True,
                "is_dm": False,
                "group_id": raw_gid,
                "user_id": raw_uid,
                "chat_key": f"g:{raw_gid}",
                "is_admin": raw_uid in ADMIN_QQ_IDS,
                "bot_qq_id": BOT_QQ_ID,
            }
            obj, raw, should_drop = _apply_ws_inbound_hooks(obj, raw, in_ctx)
            if should_drop:
                return
            if _history_archive_enabled():
                chat_history.record_onebot_event_async(
                    obj, bot_qq_id=BOT_QQ_ID, ignored_bot_ids=IGNORED_BOT_QQ_IDS
                )
            info = analyze_inbound_group_event(obj, self.bot_msg_id_set)
            if info.get("bare_at_or_reply"):
                cue = "（只@了你，请看上面刚发的几条群聊消息自然回应）"
                msg_val = obj.get("message")
                if isinstance(msg_val, list):
                    obj = dict(obj)
                    obj["message"] = list(msg_val) + [{"type": "text", "data": {"text": cue}}]
                elif isinstance(msg_val, str):
                    obj = dict(obj)
                    obj["message"] = (msg_val + " " + cue).strip()
                else:
                    obj = dict(obj)
                    obj["message"] = [{"type": "text", "data": {"text": cue}}]
                obj["raw_message"] = (str(obj.get("raw_message") or "") + " " + cue).strip()
                raw = json.dumps(obj, ensure_ascii=False)
                info["plain_text"] = cue
            chat_key = f"g:{info['group_id']}"
            repeat = (
                self.track_repeat(chat_key, obj, info)
                if _plugin_enabled("repeat_chain")
                else ""
            )
            raw = normalize_inbound_mface(obj, raw)

            if info["plain_text"].startswith("/"):
                # Only admins may invoke cc-connect slash commands directly.
                # Non-admin '/' messages are defanged to full-width '／' and handled as normal chat.
                if info["user_id"] in ADMIN_QQ_IDS:
                    cmd_word = info["plain_text"].lower().split(None, 1)[0]
                    if cmd_word in ("/compact", "/compress"):
                        self.mark_chat_busy(chat_key, actor_role="admin")
                    await self.client_ws.send_text(raw)
                    return
                obj, raw = _defang_non_admin_slash_command(obj, raw)
                info["plain_text"] = "／" + info["plain_text"][1:]

            if repeat == "skip" and not (
                info["user_id"] in ADMIN_QQ_IDS
                and (ADMIN_GROUP_ALWAYS_REPLY or info.get("priority"))
            ):
                # Just another copy of a chain: nothing new for the model to answer
                self.record_skipped(info)
                return
            if repeat == "offer":
                info["_repeat_offer"] = True
                chain = self.repeat_chains[chat_key]
                repeat_perm_ok = bot_permissions.is_allowed(
                    "repeat_follow", actor_role="autonomous", group_id=raw_gid, is_dm=False
                )
                if repeat_perm_ok and isinstance(chain.get("segs"), list):
                    if any(
                        isinstance(s, dict) and s.get("type") in ("image", "mface")
                        for s in chain["segs"]
                    ):
                        repeat_perm_ok = bot_permissions.is_allowed(
                            "send_sticker_reply",
                            actor_role="autonomous",
                            group_id=raw_gid,
                            is_dm=False,
                        )
                if not repeat_perm_ok:
                    self.record_skipped(info)
                    return
                log(
                    f"Repeat chain in {chat_key} ({chain['count']} in a row): "
                    f"asking the model whether to join: {repeat_chain.describe(chain['key'])[:40]}"
                )
                # The chain's first message may still be waiting as ambient chatter
                prev = self.latest_ambient.get(chat_key)
                if prev and prev[3].get("repeat_key") == chain["key"]:
                    self.latest_ambient.pop(chat_key, None)
                    self.record_skipped(prev[3])
                # Respect hard per-minute/per-hour rate limit even for repeat chains
                allowed, wait_secs, reason = self.group_rate_status(chat_key)
                if not allowed:
                    self.defer_group_message(chat_key, raw, "autonomous", False, info, wait_secs, reason)
                    return
                if self.is_chat_busy(chat_key):
                    self._enqueue_group_priority(chat_key, (raw, "autonomous", False, info), info)
                    return
                await self.schedule_group_paced_dispatch(
                    chat_key, raw, "autonomous", True, False, info
                )
                return

            if info["ignore"]:
                # Even when ignoring `@other` chatter from real humans, still record
                # meaningful text into per-user long-term memory!
                if info["mentioned_other_only"] and info["user_id"] not in IGNORED_BOT_QQ_IDS:
                    self.record_skipped(info)
                return

            sender_role = "admin" if info["user_id"] in ADMIN_QQ_IDS else "member"
            if sender_role == "admin":
                self.admin_last_seen_in_group[chat_key] = time.time()
                self.ambient_gate.on_addressed(chat_key)

            if info["priority"] or info["soft_call"]:
                # Someone is talking to the bot: lurking back-off no longer applies
                self.ambient_gate.on_addressed(chat_key)

            if self._append_group_burst(chat_key, raw, sender_role, info):
                return

            if info["priority"]:
                admin_exempt = self._is_admin_rate_exempt(sender_role, True, info)
                if not admin_exempt:
                    allowed, wait_secs, reason = self.group_rate_status(chat_key)
                    if not allowed:
                        self.defer_group_message(chat_key, raw, sender_role, True, info, wait_secs, reason)
                        return
                if self.is_chat_busy(chat_key):
                    self._enqueue_group_priority(chat_key, (raw, sender_role, False, info), info)
                    return
                await self.schedule_group_paced_dispatch(
                    chat_key, raw, sender_role, True, False, info
                )
                return

            # Ambient or soft-call group message
            if not _ambient_listen_enabled() and not info["soft_call"]:
                self.record_skipped(info)
                return

            allowed, wait_secs, reason = self.group_rate_status(chat_key)
            if not allowed:
                self.defer_group_message(
                    chat_key,
                    raw,
                    sender_role if info["soft_call"] else "autonomous",
                    bool(info["soft_call"]),
                    info,
                    wait_secs,
                    reason,
                )
                return

            if self.is_chat_busy(chat_key):
                if info["soft_call"]:
                    self._enqueue_group_priority(chat_key, (raw, sender_role, True, info), info)
                else:
                    # Keep only the latest ambient message per busy group; the one
                    # it replaces will never be dispatched, so record that one now
                    prev = self.latest_ambient.get(chat_key)
                    if prev:
                        self.record_skipped(prev[3])
                    self.latest_ambient[chat_key] = (raw, False, time.time(), info)
                return

            if not info["soft_call"] and not self.ambient_allow(chat_key, info, commit=False):
                self.record_skipped(info)
                return

            await self.schedule_group_paced_dispatch(
                chat_key,
                raw,
                sender_role if info["soft_call"] else "autonomous",
                False,
                bool(info["soft_call"]),
                info,
            )
            return

        await self.client_ws.send_text(raw)

    async def handle_client_message(self, raw: str):
        try:
            obj = json.loads(raw)
        except Exception:
            if self.upstream_ws and not self.upstream_ws.closed:
                await self.upstream_ws.send_text(raw)
            return

        # Belt-and-suspenders: NEVER let hardcoded busy-queue or idle-reset notices hit QQ!
        if is_blocked_outbound(obj):
            echo = obj.get("echo")
            log(f"Blocked hardcoded cc-connect system notice (echo={echo})")
            if self.client_ws and not self.client_ws.closed:
                ack = {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"message_id": 0},
                }
                if echo is not None:
                    ack["echo"] = echo
                await self.client_ws.send_text(json.dumps(ack, ensure_ascii=False))
            return

        action = obj.get("action")
        echo = obj.get("echo")
        was_repeat_follow = False
        if action in SEND_ACTIONS and _plugin_enabled("repeat_chain"):
            p = obj.get("params") or {}
            group_key = outbound_group_key(action, p)
            if extract_outbound_text(p).strip() == repeat_chain.FOLLOW_TOKEN:
                gid_for_repeat = group_key[2:] if group_key.startswith("g:") else ""
                if not gid_for_repeat or not bot_permissions.is_allowed(
                    "repeat_follow", actor_role="autonomous", group_id=gid_for_repeat, is_dm=False
                ):
                    log(f"Dropped {repeat_chain.FOLLOW_TOKEN} blocked by repeat_follow permission in {group_key or 'DM'}")
                    await self.ack_dropped_send(echo)
                    return
                # The model chose to join a repeat chain: send an exact copy
                segs = self.take_follow_token(group_key)
                if segs is None:
                    log(f"Dropped stray {repeat_chain.FOLLOW_TOKEN} (to {group_key or 'a DM'})")
                    await self.ack_dropped_send(echo)
                    return
                obj = dict(obj)
                obj["params"] = {k: v for k, v in p.items() if k != "auto_escape"}
                obj["params"]["message"] = segs
                raw = json.dumps(obj, ensure_ascii=False)
                was_repeat_follow = True
                log(f"Joining repeat chain in {group_key}")
            elif group_key and self.outbound_repeats_chain(group_key, p):
                log(f"Dropped model reply that repeats a chain already joined in {group_key}")
                await self.ack_dropped_send(echo)
                return
        send_chat_key = ""
        outbound_gid = ""
        outbound_is_dm = False
        outbound_role = "member"
        if action in SEND_ACTIONS:
            params = obj.get("params") or {}
            if action == "send_group_msg" or params.get("group_id"):
                gid = str(params.get("group_id") or "").strip()
                if gid:
                    send_chat_key = f"g:{gid}"
                    outbound_gid = gid
            elif params.get("user_id"):
                uid = str(params.get("user_id") or "").strip()
                if uid:
                    send_chat_key = f"dm:{uid}"
                    outbound_is_dm = True
            outbound_role = self.active_turn_role.get(
                send_chat_key,
                "admin" if (outbound_is_dm and send_chat_key[3:] in ADMIN_QQ_IDS) else "member",
            )
            if send_chat_key.startswith("dm:") and is_permission_prompt(params):
                self.awaiting_permission[send_chat_key] = time.time()
                log(f"Permission prompt sent to {send_chat_key}; next reply skips busy gate")

            # Hard gateway enforcement on outbound @ / @all / reply / image / CQ codes
            filtered_obj, drop_send, guard_notes = qq_actions.filter_outbound_onebot_send(
                obj,
                actor_role=outbound_role,
                group_id=outbound_gid,
                is_dm=outbound_is_dm,
                is_repeat_follow=was_repeat_follow,
            )
            if guard_notes:
                log(
                    f"Permission guard on {send_chat_key or action} ({outbound_role}): "
                    f"{', '.join(guard_notes)}"
                )
            if drop_send:
                log(f"Dropped outbound message after permission guard ({send_chat_key or action})")
                await self.ack_dropped_send(echo)
                return
            if send_chat_key.startswith("g:"):
                self.ambient_gate.on_bot_spoke(send_chat_key, time.time())
            if filtered_obj is not obj:
                obj = filtered_obj
                raw = json.dumps(obj, ensure_ascii=False)

            out_ctx = {
                "action": action,
                "is_group": (not outbound_is_dm) and bool(outbound_gid),
                "is_dm": outbound_is_dm,
                "group_id": outbound_gid,
                "user_id": send_chat_key[3:] if outbound_is_dm else "",
                "chat_key": send_chat_key,
                "actor_role": outbound_role,
                "is_repeat_follow": was_repeat_follow,
                "bot_qq_id": BOT_QQ_ID,
            }
            obj, raw, drop_by_plugin = _apply_ws_outbound_hooks(obj, raw, out_ctx)
            if drop_by_plugin:
                log(f"Dropped outbound message by plugin hook ({send_chat_key or action})")
                await self.ack_dropped_send(echo)
                return
            # The first check saw only FOLLOW_REPEAT or an earlier plugin payload.
            if is_blocked_outbound(obj):
                await self.ack_dropped_send(echo)
                return
        if action in SEND_ACTIONS and send_chat_key and _history_archive_enabled():
            post_params = obj.get("params") or {}
            if not is_permission_prompt(post_params):
                rendered_out = chat_history.render_onebot_message(
                    post_params.get("message"), bot_qq_id=BOT_QQ_ID
                )
                if rendered_out["text"]:
                    if echo is not None:
                        self.pending_outbound_archive[str(echo)] = (
                            send_chat_key,
                            rendered_out["text"],
                            rendered_out["reply_to_id"],
                            int(time.time()),
                        )
                    else:
                        chat_history.record_outbound_bot_message_async(
                            chat_key=send_chat_key,
                            text=rendered_out["text"],
                            bot_qq_id=BOT_QQ_ID,
                            bot_name=FORWARD_NICKNAME,
                            reply_to_id=rendered_out["reply_to_id"],
                        )
        if action in SEND_ACTIONS and echo is not None:
            self.pending_send_echoes[str(echo)] = (send_chat_key, time.time())
            if send_chat_key:
                self.active_send_counts[send_chat_key] += 1
            if len(self.pending_send_echoes) > 200:
                self._prune_stale_send_echoes(max_age=60.0)

        fwd = (
            build_forward_request(obj, actor_role=outbound_role)
            if _plugin_enabled("long_msg_forward")
            else None
        )
        split_followups: list[str] = []
        if fwd is not None:
            if echo is not None:
                if len(self.forward_fallbacks) > 50:
                    cutoff = time.time() - 60.0
                    for k in [k for k, (_, ts) in self.forward_fallbacks.items() if ts < cutoff]:
                        self.forward_fallbacks.pop(k, None)
                self.forward_fallbacks[str(echo)] = (raw, time.time())
            nodes = fwd["params"]["messages"]
            log(
                f"Long reply ({sum(len(n['data']['content'][0]['data']['text']) for n in nodes)} chars) "
                f"-> {fwd['action']} with {len(nodes)} node(s) (echo={echo})"
            )
            raw = json.dumps(fwd, ensure_ascii=False)
        elif (
            SPLIT_REPLY_ENABLED
            and action in SEND_ACTIONS
            and send_chat_key
            and not was_repeat_follow
            and send_chat_key not in self.burst_chats
            and not is_permission_prompt(obj.get("params") or {})
        ):
            first_obj, followups = split_outbound_for_bubbles(
                obj,
                min_chars=SPLIT_REPLY_MIN_CHARS,
                max_parts=SPLIT_REPLY_MAX_PARTS,
            )
            if followups:
                obj = first_obj
                raw = json.dumps(obj, ensure_ascii=False)
                split_followups = followups
                log(
                    f"Split outbound reply into {1 + len(followups)} bubbles "
                    f"in {send_chat_key} (1 turn / 1 quota)"
                )

        if self.upstream_ws and not self.upstream_ws.closed:
            try:
                await self.upstream_ws.send_text(raw)
                if split_followups:
                    uid_for_split = send_chat_key[3:] if outbound_is_dm else ""
                    if send_chat_key:
                        self.active_send_counts[send_chat_key] += 1
                    self._spawn_bg(
                        self._send_split_followups(
                            send_chat_key,
                            outbound_gid,
                            uid_for_split,
                            outbound_is_dm,
                            split_followups,
                        )
                    )
            except BaseException:
                self._cleanup_send_echo(echo)
                if echo is not None:
                    self.forward_fallbacks.pop(str(echo), None)
                raise
        else:
            self._cleanup_send_echo(echo)
            if echo is not None:
                self.forward_fallbacks.pop(str(echo), None)

    async def _resume_pending(self):
        # Only keep unsent work over short reconnects. Never replay completed turns.
        gap = 0 if self.disconnected_at is None else time.monotonic() - self.disconnected_at
        self.disconnected_at = None
        if gap > BUSY_TTL_SECS:
            self.pending_group_paced.clear()
        for key, queue in list(self.priority_queues.items()):
            ttl = DM_BUSY_TTL_SECS if key.startswith("dm:") else BUSY_TTL_SECS
            if not queue or gap > ttl:
                self.priority_queues.pop(key, None)
                continue
            await self.drain_next(key)
        for key in list(self.pending_group_paced):
            self.group_pace_tasks[key] = asyncio.create_task(self._run_group_paced_dispatch(key, 0))
        for key, queue in self.deferred_group_msgs.items():
            if queue:
                self._schedule_deferred_flush(key, 0)

    async def handle_client_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            cws = await asyncio.wait_for(ws_server_handshake(reader, writer), timeout=15.0)
        except Exception as e:
            log(f"Client WS handshake failed: {e}")
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        try:
            uws = await asyncio.wait_for(
                ws_client_connect(UPSTREAM_WS_URL, token=NAPCAT_WS_TOKEN), timeout=15.0
            )
        except Exception as e:
            log(f"Failed to connect upstream NapCat WS ({UPSTREAM_WS_URL}): {e}")
            await cws.close()
            return

        log("cc-connect connected to ws-guard")
        # Close any previous stale connection cleanly ONLY after both handshakes succeeded
        old_cws = self.client_ws
        old_uws = self.upstream_ws
        self.client_ws = cws
        self.upstream_ws = uws
        if old_cws and not old_cws.closed:
            await old_cws.close()
        if old_uws and not old_uws.closed:
            await old_uws.close()

        old_tasks = [*self.release_tasks.values(), *self.group_pace_tasks.values(),
                     *self.group_defer_tasks.values(), *self.dm_retry_tasks.values(),
                     *self.dm_pace_tasks.values()]
        for task in old_tasks:
            task.cancel()
        if old_tasks:
            await asyncio.gather(*old_tasks, return_exceptions=True)
        self.release_tasks.clear()
        self.group_pace_tasks.clear()
        self.dm_retry_tasks.clear()
        self.dm_pace_tasks.clear()
        self.burst_deadlines.clear()
        self.burst_chats.clear()
        self.busy_chats.clear()
        self.active_turn_role.clear()
        self.awaiting_permission.clear()
        self.latest_ambient.clear()
        self.pending_send_echoes.clear()
        self.pending_outbound_archive.clear()
        self.active_send_counts.clear()
        self.forward_fallbacks.clear()
        await self._resume_pending()
        log(f"Connected upstream to NapCat WS ({UPSTREAM_WS_URL})")

        async def pump_upstream():
            try:
                while True:
                    msg = await uws.recv_text()
                    await self.handle_upstream_message(msg)
            except WSClosed:
                pass
            except Exception as e:
                log(f"Upstream pump error: {e}")

        async def pump_client():
            try:
                while True:
                    msg = await cws.recv_text()
                    await self.handle_client_message(msg)
            except WSClosed:
                pass
            except Exception as e:
                log(f"Client pump error: {e}")

        t1 = asyncio.create_task(pump_upstream())
        t2 = asyncio.create_task(pump_client())
        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await cws.close()
        await uws.close()
        if self.client_ws is cws:
            self.disconnected_at = time.monotonic()
            self.client_ws = None
        if self.upstream_ws is uws:
            self.upstream_ws = None
        log("Bridge session closed")


class UDPDoneProtocol(asyncio.DatagramProtocol):
    def __init__(self, bridge: GuardBridge):
        self.bridge = bridge

    def datagram_received(self, data: bytes, addr):
        try:
            obj = json.loads(data.decode("utf-8", errors="ignore"))
            busy_key = obj.get("busy_chat_key")
            if busy_key:
                self.bridge.mark_chat_busy(str(busy_key), actor_role="system")
            chat_key = obj.get("done_chat_key")
            if chat_key:
                silent = bool(obj.get("silent", False))
                # woke_model / ambient are newer fields; an older wrapper omits them,
                # which counts as "no model call" and never grows the back-off.
                self.bridge.ambient_gate.on_turn_done(
                    str(chat_key),
                    silent=silent,
                    woke_model=bool(obj.get("woke_model", False)),
                    ambient=bool(obj.get("ambient", False)),
                )
                self.bridge.schedule_chat_release(str(chat_key), silent=silent)
        except Exception:
            pass

    def error_received(self, exc):
        # Ignore transient Windows IOCP WSAECONNRESET errors on UDP sockets
        pass


async def _memory_idle_flush_loop():
    """Periodically flush idle chat windows with undistilled raw_messages."""
    try:
        # Gentle startup catch-up so pre-restart pending messages flush soon after reboot
        await asyncio.sleep(30.0)
        cycle = 0
        while True:
            cycle += 1
            try:
                if _plugin_enabled("memory_extraction"):
                    res = await asyncio.to_thread(user_memory.run_idle_flush)
                    if isinstance(res, dict) and res.get("windows_flushed", 0) > 0:
                        log(
                            f"Memory idle flush: flushed {res.get('windows_flushed', 0)}/"
                            f"{res.get('windows_checked', 0)} window(s)"
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"Memory idle flush error: {exc}")

            if cycle % 10 == 0:
                try:
                    ckpt = await asyncio.to_thread(user_memory.checkpoint_wal, mode="PASSIVE")
                    if isinstance(ckpt, dict) and ckpt.get("log_frames", 0) > 0:
                        log(
                            "Memory WAL PASSIVE checkpoint: "
                            f"checkpointed={ckpt.get('checkpointed_frames', 0)}/"
                            f"{ckpt.get('log_frames', 0)} frames"
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log(f"Memory WAL checkpoint error: {exc}")

            await asyncio.sleep(180.0)
    except asyncio.CancelledError:
        return


async def _memory_sleep_loop():
    """Periodically check and run the overnight Sleep memory maintenance cycle."""
    try:
        while True:
            await asyncio.sleep(300.0)
            try:
                sleep_on = _plugin_enabled("memory_sleep")
                keep_cleanup = bool(
                    _plugin_setting("memory_sleep", "keep_rule_cleanup", True)
                )
                if not sleep_on and not keep_cleanup:
                    continue
                ready, reason = await asyncio.to_thread(user_memory.should_run_sleep)
                if ready:
                    if sleep_on:
                        log(f"Starting memory sleep cycle ({reason})")
                        report = await asyncio.to_thread(user_memory.run_sleep_cycle)
                    else:
                        log(
                            f"Starting memory sleep rule-only cleanup ({reason}, "
                            "memory_sleep plugin disabled, llm_fn=False)"
                        )
                        report = await asyncio.to_thread(
                            user_memory.run_sleep_cycle, llm_fn=False
                        )
                    if isinstance(report, dict) and report.get("ran"):
                        log(
                            "Memory sleep cycle finished: "
                            f"merged={report.get('merged_duplicates', 0)}, "
                            f"conflicts_resolved={report.get('conflicts_resolved', 0)}, "
                            f"conflicts_flagged={report.get('conflicts_flagged', 0)}, "
                            f"profiles={report.get('profiles_refreshed', 0)}, "
                            f"archived={report.get('archived_count', 0)}, "
                            f"purged_raw={report.get('purged_raw_count', 0)}, "
                            f"embeddings={report.get('embeddings_backfilled', 0)}, "
                            f"interrupted={report.get('interrupted', False)}"
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"Memory sleep cycle error: {exc}")
    except asyncio.CancelledError:
        return


def _extract_sync_count(res: dict, *keys) -> int:
    for k in keys:
        v = res.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            return v
        if isinstance(v, list):
            return len(v)
    return 0


async def _group_request_sync_loop(bridge: GuardBridge):
    """Periodically sync group join requests from NapCat HTTP API as a fail-safe."""
    if group_requests is None:
        return
    try:
        await asyncio.sleep(4.0)
        while True:
            try:
                res = await asyncio.to_thread(
                    group_requests.sync_from_napcat,
                    napcat_call=_napcat_http_post,
                )
                if isinstance(res, dict):
                    added = _extract_sync_count(
                        res, "synced_new", "added", "new", "new_count", "inserted"
                    )
                    updated = _extract_sync_count(
                        res, "synced_updated", "updated", "updated_count"
                    )
                    if added > 0 or updated > 0:
                        log(f"Group request sync: added={added}, updated={updated}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"Group request sync error: {exc}")

            disconnected = bridge.upstream_ws is None or bridge.upstream_ws.closed
            await asyncio.sleep(30.0 if disconnected else 120.0)
    except asyncio.CancelledError:
        return


async def _billing_scheduler_loop():
    """Periodically check API budget threshold alerts and scheduled daily billing report."""
    try:
        import billing as _billing_mod
    except Exception:
        return
    try:
        await asyncio.sleep(20.0)
        while True:
            try:
                res = await asyncio.to_thread(
                    _billing_mod.check_and_run_scheduled_tasks,
                    _napcat_http_post,
                )
                acts = res.get("actions") if isinstance(res, dict) else None
                if acts:
                    log(f"Billing scheduler executed: {', '.join(acts)}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"Billing scheduler error: {exc}")
            await asyncio.sleep(15.0)
    except asyncio.CancelledError:
        return


async def _bili_surf_loop():
    """Periodically run read-only Bilibili browsing and optional scheduled group sharing."""
    try:
        import bili_surf as _bili_mod
    except Exception:
        return
    try:
        await asyncio.sleep(45.0)
        while True:
            try:
                res = await asyncio.to_thread(
                    _bili_mod.check_and_run_scheduled_tasks,
                    _napcat_http_post,
                )
                acts = res.get("actions") if isinstance(res, dict) else None
                if acts:
                    log(f"Bili surf scheduler executed: {', '.join(acts)}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"Bili surf scheduler error: {exc}")
            await asyncio.sleep(120.0)
    except asyncio.CancelledError:
        return


async def _companion_loop():
    """Periodically run morning/night greetings, proactive owner sharing, and nightly diary."""
    try:
        import companion as _comp_mod
    except Exception:
        return
    try:
        await asyncio.sleep(35.0)
        while True:
            try:
                res = await asyncio.to_thread(
                    _comp_mod.check_and_run_scheduled_tasks,
                    _napcat_http_post,
                )
                acts = res.get("actions") if isinstance(res, dict) else None
                if acts:
                    log(f"Companion scheduler executed: {', '.join(acts)}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"Companion scheduler error: {exc}")
            await asyncio.sleep(60.0)
    except asyncio.CancelledError:
        return


async def async_main():
    bridge = GuardBridge()
    loop = asyncio.get_running_loop()

    transport, _ = await loop.create_datagram_endpoint(
        lambda: UDPDoneProtocol(bridge),
        local_addr=(LISTEN_HOST, UDP_NOTIFY_PORT),
    )
    server = await asyncio.start_server(
        bridge.handle_client_connection, LISTEN_HOST, LISTEN_PORT
    )
    log(
        f"Listening WS on ws://{LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM_WS_URL} "
        f"(UDP done notify on {LISTEN_HOST}:{UDP_NOTIFY_PORT})"
    )
    bg_tasks = [
        asyncio.create_task(_memory_idle_flush_loop()),
        asyncio.create_task(_memory_sleep_loop()),
        asyncio.create_task(_group_request_sync_loop(bridge)),
        asyncio.create_task(_billing_scheduler_loop()),
        asyncio.create_task(_bili_surf_loop()),
        asyncio.create_task(_companion_loop()),
    ]
    try:
        async with server:
            await server.serve_forever()
    finally:
        for task in bg_tasks:
            task.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        transport.close()


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    missing = [k for k, v in (("BOT_QQ_ID", BOT_QQ_ID), ("NAPCAT_TOKEN", NAPCAT_TOKEN), ("ADMIN_QQ_IDS", ADMIN_QQ_IDS)) if not v]
    if missing:
        log(f"Missing settings {missing}: check bot.env ({bot_env.ENV_FILE})")
        sys.exit(2)
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        pass
