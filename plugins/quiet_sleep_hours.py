"""Scheduled Sleep / Quiet-Hours Hibernation Plugin.

Allows the bot to enter scheduled hibernation during configured Beijing-time
(UTC+8) windows — either **deep sleep** (0-Token silent drop at ws-guard) or
**light sleep** (drastically lowered reply probability + sleepy persona hint).

Features:
1. Flexible time window (`start_time` ~ `end_time`, `HH:MM`, supports both
   same-day ranges like `01:00`~`07:30` / `13:00`~`14:30` and overnight
   wraparound like `23:30`~`07:30`).
2. Two modes:
   - ``deep``: silently drop non-exempt messages at ws-guard (0 Token cost).
   - ``light``: pass addressed / DM messages at ``addressed_pass_pct``% and
     ambient group chatter at ``ambient_pass_pct``%; inject a sleepy prompt
     section when awakened.
3. Admin immunity (`admin_exempt`, default True): owner (`ADMIN_QQ_IDS`) can
   always wake / talk to the bot even during sleep hours.
4. Instant 0-Token Admin DM slash commands:
   - ``/休眠状态`` -> show current hibernation status and schedule
   - ``/立即休眠 [分钟]`` -> force-sleep immediately for N minutes (default 60)
   - ``/唤醒`` / ``/取消休眠`` -> cancel manual sleep or snooze current window
"""

from __future__ import annotations

import datetime
import json
import os
import random
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401
import onebot_common  # noqa: E402
from bot_plugins import BotPlugin  # noqa: E402
from file_lock import file_lock  # noqa: E402

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

STATE_FILE = os.path.join(_SCRIPT_DIR, "data", "quiet_sleep_state.json")
STATE_LOCK = os.path.join(_SCRIPT_DIR, "data", "quiet_sleep_state.lock")

_HHMM_RE = re.compile(r"^\s*(\d{1,2})(?::(\d{1,2}))?\s*$")

# 0-Token Admin DM commands
_CMD_STATUS_RE = re.compile(r"^[/!！]?(?:休眠状态|睡眠状态|休眠设置)\s*$")
_CMD_SLEEP_NOW_RE = re.compile(r"^[/!！]?(?:立即休眠|马上休眠|开始休眠|去睡觉)(?:\s+(\d+))?\s*$")
_CMD_WAKE_RE = re.compile(r"^[/!！]?(?:唤醒|取消休眠|结束休眠|起床)\s*$")

_STATE_MEM_LOCK = threading.Lock()
_STATE_MEM_CACHE: Dict[str, Any] = {"mtime": -1.0, "data": {}}


def parse_hhmm(raw: Any, fallback_mins: int) -> int:
    """Parse 'HH:MM' or 'HH' into minutes since midnight (0..1439)."""
    s = str(raw or "").strip()
    m = _HHMM_RE.match(s)
    if not m:
        return fallback_mins
    h = int(m.group(1))
    mi = int(m.group(2) or 0)
    if h == 24 and mi == 0:
        return 0
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h * 60 + mi
    return fallback_mins


def is_in_time_window(now_mins: int, start_mins: int, end_mins: int) -> bool:
    """Return True if now_mins falls in [start_mins, end_mins), supporting wraparound."""
    if start_mins == end_mins:
        return False
    if start_mins < end_mins:
        return start_mins <= now_mins < end_mins
    return now_mins >= start_mins or now_mins < end_mins


def _now_cn(now_ts: Optional[float] = None) -> datetime.datetime:
    if now_ts is None:
        return datetime.datetime.now(tz=TZ_CN)
    return datetime.datetime.fromtimestamp(float(now_ts), tz=TZ_CN)


def _format_hhmm(mins: int) -> str:
    m = max(0, min(1439, int(mins)))
    return f"{m // 60:02d}:{m % 60:02d}"


def load_override_state(force: bool = False) -> Dict[str, Any]:
    """Hot-reload manual sleep/wake override state (mtime-cached)."""
    with _STATE_MEM_LOCK:
        try:
            mtime = os.path.getmtime(STATE_FILE)
        except OSError:
            _STATE_MEM_CACHE["mtime"] = -1.0
            _STATE_MEM_CACHE["data"] = {}
            return {}
        if not force and mtime == _STATE_MEM_CACHE["mtime"]:
            return dict(_STATE_MEM_CACHE["data"])
        try:
            with open(STATE_FILE, "r", encoding="utf-8-sig") as fh:
                parsed = json.load(fh)
            data = parsed if isinstance(parsed, dict) else {}
        except Exception:
            data = {}
        _STATE_MEM_CACHE["mtime"] = mtime
        _STATE_MEM_CACHE["data"] = data
        return dict(data)


def _save_override_state(data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    bot_env.atomic_write_text(STATE_FILE, payload + "\n")
    with _STATE_MEM_LOCK:
        try:
            _STATE_MEM_CACHE["mtime"] = os.path.getmtime(STATE_FILE)
        except OSError:
            _STATE_MEM_CACHE["mtime"] = -1.0
        _STATE_MEM_CACHE["data"] = dict(data)


def set_manual_sleep(minutes: int = 60, *, now_ts: Optional[float] = None) -> int:
    """Force hibernation immediately for `minutes` minutes (clamped 1..1440)."""
    now = time.time() if now_ts is None else float(now_ts)
    clamped = max(1, min(1440, int(minutes or 60)))
    until = int(now + clamped * 60)
    with file_lock(STATE_LOCK, exclusive=True, timeout=3.0):
        _save_override_state({"force_sleep_until": until, "wake_until": 0, "updated_at": int(now)})
    return clamped


def set_manual_wake(snooze_hours: float = 8.0, *, now_ts: Optional[float] = None) -> None:
    """Cancel manual sleep and snooze any currently active scheduled sleep window."""
    now = time.time() if now_ts is None else float(now_ts)
    until = int(now + max(1.0, float(snooze_hours)) * 3600.0)
    with file_lock(STATE_LOCK, exclusive=True, timeout=3.0):
        _save_override_state({"force_sleep_until": 0, "wake_until": until, "updated_at": int(now)})


def get_sleep_status(
    settings: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute whether hibernation is currently active and why."""
    now = time.time() if now_ts is None else float(now_ts)
    dt = _now_cn(now)
    now_mins = dt.hour * 60 + dt.minute

    start_mins = parse_hhmm(settings.get("start_time", "01:00"), 60)
    end_mins = parse_hhmm(settings.get("end_time", "07:30"), 450)
    mode = str(settings.get("mode", "light") or "light").strip().lower()
    if mode not in ("light", "deep"):
        mode = "light"

    override = load_override_state()
    force_until = float(override.get("force_sleep_until") or 0)
    wake_until = float(override.get("wake_until") or 0)

    in_schedule = is_in_time_window(now_mins, start_mins, end_mins)
    if force_until > now:
        active = True
        source = "manual_sleep"
    elif wake_until > now:
        active = False
        source = "manual_wake"
    elif in_schedule:
        active = True
        source = "schedule"
    else:
        active = False
        source = "awake"

    return {
        "active": active,
        "source": source,
        "mode": mode,
        "now_str": dt.strftime("%H:%M"),
        "window_str": f"{_format_hhmm(start_mins)}~{_format_hhmm(end_mins)}",
        "force_sleep_until": int(force_until) if force_until > now else 0,
        "wake_until": int(wake_until) if wake_until > now else 0,
    }


def _extract_plain_text(event: Dict[str, Any]) -> str:
    msg = event.get("message")
    if isinstance(msg, list):
        parts = []
        for seg in msg:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(str((seg.get("data") or {}).get("text") or ""))
        if parts:
            return "".join(parts).strip()
    raw = event.get("raw_message")
    if isinstance(raw, str):
        return re.sub(r"\[CQ:[^\]]+\]", "", raw).strip()
    return ""


def _bot_call_names() -> List[str]:
    raw = os.environ.get("BOT_CALL_NAMES", "哈基米,小哈基米")
    return [x.strip().lower() for x in raw.split(",") if x.strip()]


def _is_group_event_addressed(event: Dict[str, Any], bot_qq_id: str) -> bool:
    """Fast heuristic for whether a group message directly @s, replies, or calls the bot."""
    msg = event.get("message")
    bot_id = str(bot_qq_id or "").strip()
    if isinstance(msg, list):
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            st = seg.get("type")
            data = seg.get("data") or {}
            if st == "at" and bot_id and str(data.get("qq") or "").strip() == bot_id:
                return True
            if st == "reply":
                # Conservative: treat reply as potentially addressed so light-sleep roll uses addressed_pass_pct
                return True
    elif isinstance(msg, str):
        if bot_id and f"[CQ:at,qq={bot_id}]" in msg:
            return True
        if "[CQ:reply," in msg:
            return True

    plain = _extract_plain_text(event).lower()
    if plain:
        for name in _bot_call_names():
            if name in plain:
                return True
    return False


def _napcat_send_dm_async(user_id: str, text: str) -> None:
    if not user_id or not str(user_id).isdigit() or not text:
        return

    def _send():
        try:
            base = os.environ.get("NAPCAT_HTTP_URL", "http://127.0.0.1:3000").rstrip("/")
            token = os.environ.get("NAPCAT_TOKEN", "")
            onebot_common.napcat_api_post(
                base,
                token,
                "send_private_msg",
                {"user_id": int(user_id), "message": text},
                timeout=5.0,
            )
        except Exception as exc:
            sys.stderr.write(f"[quiet-sleep] send_private_msg error: {exc}\n")

    threading.Thread(target=_send, daemon=True).start()


def _clamp_pct(val: Any, default: int) -> int:
    try:
        return max(0, min(100, int(val)))
    except (TypeError, ValueError):
        return default


class QuietSleepHoursPlugin(BotPlugin):
    id = "quiet_sleep_hours"
    name = "定时休眠 / 夜间降频"
    version = "1.0.0"
    category = "interaction"
    order = 12
    description = (
        "在指定北京时间时段（如 01:00~07:30）让 AI 自动进入休眠：支持「深度休眠（0 Token 完全静默）」"
        "或「浅度休眠（大幅降低回复概率并在被吵醒时带点困意回复）」，主人（AI 管理员）默认免休眠，"
        "也支持私聊 /休眠状态、/立即休眠、/唤醒 实时控制。"
    )
    author = "内置"
    builtin = True
    default_enabled = True
    hot_reload = True
    affects_sandbox_prompt = False
    related_views = ("config", "overview")

    token_impact = {
        "level": "low",
        "per_turn_tokens": 0,
        "per_session_tokens": 0,
        "background_llm": False,
        "extra_turns": False,
        "summary": "休眠时段在 ws-guard 网关层直接 0 Token 拦截大部分或全部消息，显著节省夜间 API 消耗",
    }

    settings_schema = (
        {
            "key": "mode",
            "label": "休眠模式",
            "type": "select",
            "default": "light",
            "options": [
                {"value": "light", "label": "浅度休眠（大幅降低回复概率）"},
                {"value": "deep", "label": "深度休眠（完全静默，0 Token 拦截）"},
            ],
            "description": "浅度休眠按下方概率随机放行少量消息；深度休眠则在休眠时段内完全不回非豁免消息",
        },
        {
            "key": "start_time",
            "label": "休眠开始时间（北京时间 HH:MM）",
            "type": "str",
            "default": "01:00",
            "description": "例如 01:00 或 23:30（支持跨零点；若开始与结束相同则不自动触发）",
        },
        {
            "key": "end_time",
            "label": "休眠结束时间（北京时间 HH:MM）",
            "type": "str",
            "default": "07:30",
            "description": "例如 07:30 或 08:00，到达该时间自动恢复正常活跃",
        },
        {
            "key": "addressed_pass_pct",
            "label": "浅度休眠：被 @ / 点名 / 私信放行概率（%）",
            "type": "int",
            "default": 20,
            "min": 0,
            "max": 100,
            "description": "浅度休眠时，群里有人 @/回复/点名 或非管理员私信，有多大概率把机器人吵醒（0=完全装睡，20=约五分之一概率回）",
        },
        {
            "key": "ambient_pass_pct",
            "label": "浅度休眠：未点名闲聊放行概率（%）",
            "type": "int",
            "default": 5,
            "min": 0,
            "max": 100,
            "description": "浅度休眠时，群里普通水群（未 @ 你）的放行概率（建议 0~5%，设为 0 则夜间绝不主动潜水冒泡）",
        },
        {
            "key": "affect_dm",
            "label": "同时对非管理员私信生效",
            "type": "bool",
            "default": True,
            "description": "开启后，休眠时段内非管理员私聊/群临时会话也会同样休眠或降频",
        },
        {
            "key": "admin_exempt",
            "label": "主人（AI 管理员）免休眠",
            "type": "bool",
            "default": True,
            "description": "开启后，你自己（ADMIN_QQ_IDS）在私聊或群里发消息不受休眠限制，随时能叫醒机器人",
        },
        {
            "key": "inject_sleepy_prompt",
            "label": "被吵醒时注入困倦语气提示",
            "type": "bool",
            "default": True,
            "description": "浅度休眠期间偶发被吵醒回复时，提示 AI 保持迷糊困倦、简短回复（没要紧事也可 NO_REPLY 继续睡）",
        },
        {
            "key": "enable_admin_commands",
            "label": "启用管理员私聊 0-Token 休眠指令",
            "type": "bool",
            "default": True,
            "description": "允许管理员私聊发送 /休眠状态、/立即休眠 [分钟]、/唤醒 直接控制，不消耗 Token",
        },
    )

    def _handle_admin_dm_command(
        self, event: Dict[str, Any], uid: str, settings: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        if not bool(settings.get("enable_admin_commands", True)):
            return None
        plain = _extract_plain_text(event)
        if not plain:
            return None

        if _CMD_STATUS_RE.match(plain):
            st = get_sleep_status(settings)
            mode_cn = "深度休眠（完全静默）" if st["mode"] == "deep" else "浅度休眠（大幅降频）"
            state_cn = {
                "manual_sleep": "手动强制休眠中",
                "manual_wake": "已手动唤醒（暂缓休眠）",
                "schedule": "定时休眠时段生效中",
                "awake": "正常清醒中",
            }.get(st["source"], st["source"])
            addr_p = _clamp_pct(settings.get("addressed_pass_pct", 20), 20)
            amb_p = _clamp_pct(settings.get("ambient_pass_pct", 5), 5)
            msg = (
                f"当前休眠状态：{state_cn}\n"
                f"北京时间：{st['now_str']} | 定时窗口：{st['window_str']}\n"
                f"模式：{mode_cn}"
                + (f"（被点名/私信 {addr_p}%，闲聊 {amb_p}%）" if st["mode"] == "light" else "")
                + f"\n主人免休眠：{'开启' if settings.get('admin_exempt', True) else '关闭'}\n"
                "快捷指令：/立即休眠 [分钟] ｜ /唤醒 ｜ /休眠状态"
            )
            _napcat_send_dm_async(uid, msg)
            return {"drop": True}

        m_slp = _CMD_SLEEP_NOW_RE.match(plain)
        if m_slp:
            mins = int(m_slp.group(1)) if m_slp.group(1) else 60
            actual = set_manual_sleep(mins)
            mode_cn = "深度休眠" if str(settings.get("mode", "light")).lower() == "deep" else "浅度降频休眠"
            _napcat_send_dm_async(
                uid,
                f"收到，已进入{mode_cn}（持续 {actual} 分钟）。期间发 /唤醒 可随时叫醒我。",
            )
            return {"drop": True}

        if _CMD_WAKE_RE.match(plain):
            set_manual_wake(snooze_hours=8.0)
            _napcat_send_dm_async(uid, "已唤醒，恢复正常回复状态（当前休眠窗口已暂缓）。")
            return {"drop": True}

        return None

    def on_ws_inbound(
        self,
        event: Dict[str, Any],
        ctx: Dict[str, Any],
        settings: Dict[str, Any],
        *,
        now_ts: Optional[float] = None,
        rand_fn: Optional[Callable[[], float]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(event, dict):
            return None
        post_type = str(event.get("post_type") or "").strip().lower()
        if post_type and post_type != "message":
            return None
        uid = str(ctx.get("user_id") or event.get("user_id") or "").strip()
        is_admin = bool(ctx.get("is_admin"))
        is_dm = bool(ctx.get("is_dm"))

        # Admin DM 0-Token management commands always work
        if is_admin and is_dm and uid:
            cmd_res = self._handle_admin_dm_command(event, uid, settings)
            if cmd_res is not None:
                return cmd_res

        # Admin immunity when admin_exempt is enabled
        if is_admin and bool(settings.get("admin_exempt", True)):
            return None

        # Respect affect_dm toggle for non-admin DMs
        if is_dm and not bool(settings.get("affect_dm", True)):
            return None

        status = get_sleep_status(settings, now_ts=now_ts)
        if not status["active"]:
            return None

        # Deep sleep: 0-Token silent drop for every non-exempt message
        if status["mode"] == "deep":
            return {"drop": True}

        # Light sleep: drastically lower pass-through probability
        if is_dm:
            pass_pct = _clamp_pct(settings.get("addressed_pass_pct", 20), 20)
        else:
            bot_qq_id = str(ctx.get("bot_qq_id") or os.environ.get("BOT_QQ_ID", "")).strip()
            addressed = _is_group_event_addressed(event, bot_qq_id)
            if addressed:
                pass_pct = _clamp_pct(settings.get("addressed_pass_pct", 20), 20)
            else:
                pass_pct = _clamp_pct(settings.get("ambient_pass_pct", 5), 5)

        if pass_pct <= 0:
            return {"drop": True}
        if pass_pct >= 100:
            return None

        roll = (rand_fn or random.random)() * 100.0
        if roll >= pass_pct:
            return {"drop": True}
        return None

    def on_prompt_sections(
        self, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> List[str]:
        if not bool(settings.get("inject_sleepy_prompt", True)):
            return []
        if ctx.get("is_admin") and bool(settings.get("admin_exempt", True)):
            return []
        if ctx.get("is_dm") and not bool(settings.get("affect_dm", True)):
            return []
        status = get_sleep_status(settings)
        if not status["active"]:
            return []
        return [
            f"[休眠时段状态: 现在是北京时间 {status['now_str']}，处于你的定时休眠时段（{status['window_str']}）。"
            "你正迷迷糊糊打瞌睡，被吵醒后回复可以更简短、带一点困倦感；如果对方只是普通水群或没啥要紧事，直接输出 NO_REPLY 继续睡]"
        ]
