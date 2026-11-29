"""AI autonomous user ignore / cold-shoulder plugin.

Allows the AI to voluntarily ignore a specific QQ user (even when that user
@mentions, replies to, or DMs the bot) for a chosen duration (or permanently),
enforced directly at the ws-guard gateway with 0 Token cost while ignored.

Inline directives (automatically stripped before sending to QQ):
- ``[[IGNORE:123456789 mins=60 reason="刷屏烦人"]]``
- ``[[IGNORE:123456789 mins=-1 reason="恶意骚扰"]]`` (permanent if allowed)
- ``[[UNIGNORE:123456789]]``

Safety:
- Administrators (`ADMIN_QQ_IDS`) and the bot itself (`BOT_QQ_ID`) are ALWAYS
  immune and can never be ignored.
- State persists in ``data/ai_ignored_users.json`` with cross-process locking
  and mtime-based hot-reloading in ``onebot-ws-guard.py``.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401
from bot_plugins import BotPlugin  # noqa: E402
from file_lock import file_lock  # noqa: E402

IGNORE_FILE = os.path.join(_SCRIPT_DIR, "data", "ai_ignored_users.json")
IGNORE_LOCK = os.path.join(_SCRIPT_DIR, "data", "ai_ignored_users.lock")

_IGNORE_RE = re.compile(
    r"\[\[\s*(?:QQ:)?IGNORE\s*[:\s]\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)
_UNIGNORE_RE = re.compile(
    r"\[\[\s*(?:QQ:)?UNIGNORE\s*[:\s]\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)
_QQ_DIGITS_RE = re.compile(r"\b(\d{5,13})\b")
_MINS_RE = re.compile(r"(?:mins|minutes|min|m)\s*=\s*(-?\d+)", re.IGNORECASE)
_REASON_RE = re.compile(r'reason\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s\]]+))', re.IGNORECASE)

_MEM_LOCK = threading.Lock()
_MEM_CACHE: Dict[str, Any] = {"mtime": -1.0, "data": {}}


def _protected_qq_ids() -> set[str]:
    out: set[str] = set()
    for key in ("ADMIN_QQ_IDS", "BOT_QQ_ID"):
        raw = os.environ.get(key, "")
        for part in str(raw).split(","):
            s = part.strip()
            if s.isdigit():
                out.add(s)
    return out


def load_ignore_map(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """Hot-reload `data/ai_ignored_users.json` (mtime-cached, pruned of expired entries)."""
    with _MEM_LOCK:
        try:
            mtime = os.path.getmtime(IGNORE_FILE)
        except OSError:
            _MEM_CACHE["mtime"] = -1.0
            _MEM_CACHE["data"] = {}
            return {}
        if not force and mtime == _MEM_CACHE["mtime"]:
            raw_map = _MEM_CACHE["data"]
        else:
            try:
                with open(IGNORE_FILE, "r", encoding="utf-8-sig") as fh:
                    parsed = json.load(fh)
                raw_map = parsed.get("users") if isinstance(parsed, dict) and isinstance(parsed.get("users"), dict) else (
                    parsed if isinstance(parsed, dict) else {}
                )
            except Exception:
                raw_map = {}
            _MEM_CACHE["mtime"] = mtime
            _MEM_CACHE["data"] = raw_map

    now = time.time()
    active: Dict[str, Dict[str, Any]] = {}
    for uid, entry in raw_map.items():
        if not isinstance(entry, dict):
            continue
        exp = float(entry.get("expires_at") or 0)
        # expires_at == 0 means permanent ignore
        if exp > 0 and now >= exp:
            continue
        active[str(uid)] = entry
    return active


def _save_ignore_map(users: Dict[str, Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(IGNORE_FILE), exist_ok=True)
    payload = json.dumps(
        {"version": 1, "updated_at": int(time.time()), "users": users},
        ensure_ascii=False,
        indent=2,
    )
    bot_env.atomic_write_text(IGNORE_FILE, payload + "\n")
    with _MEM_LOCK:
        try:
            _MEM_CACHE["mtime"] = os.path.getmtime(IGNORE_FILE)
        except OSError:
            _MEM_CACHE["mtime"] = -1.0
        _MEM_CACHE["data"] = dict(users)


def set_user_ignored(
    qq: str,
    *,
    mins: int = 60,
    reason: str = "",
    group_id: str = "",
    max_mins: int = 10080,
    allow_permanent: bool = True,
) -> bool:
    uid = str(qq or "").strip()
    if not uid.isdigit() or uid in _protected_qq_ids():
        return False

    now = time.time()
    if mins < 0 and allow_permanent:
        expires_at = 0.0
        eff_mins = -1
    else:
        clamped = max(1, min(int(max_mins or 10080), max(1, int(mins or 60))))
        expires_at = now + clamped * 60.0
        eff_mins = clamped

    with file_lock(IGNORE_LOCK, exclusive=True, timeout=3.0):
        users = load_ignore_map(force=True)
        users[uid] = {
            "qq": uid,
            "reason": str(reason or "不想理对方")[:120],
            "group_id": str(group_id or ""),
            "mins": eff_mins,
            "created_at": int(now),
            "expires_at": int(expires_at),
        }
        _save_ignore_map(users)
    sys.stderr.write(
        f"[ai-ignore] ignored qq={uid} mins={eff_mins} reason={reason!r} group={group_id!r}\n"
    )
    return True


def remove_user_ignored(qq: str) -> bool:
    uid = str(qq or "").strip()
    if not uid.isdigit():
        return False
    with file_lock(IGNORE_LOCK, exclusive=True, timeout=3.0):
        users = load_ignore_map(force=True)
        if uid not in users:
            return False
        users.pop(uid, None)
        _save_ignore_map(users)
    sys.stderr.write(f"[ai-ignore] unignored qq={uid}\n")
    return True


def _parse_ignore_args(body: str, fallback_qq: str, default_mins: int) -> tuple[str, int, str]:
    m_qq = _QQ_DIGITS_RE.search(body)
    uid = m_qq.group(1) if m_qq else str(fallback_qq or "").strip()

    m_mins = _MINS_RE.search(body)
    if m_mins:
        try:
            mins = int(m_mins.group(1))
        except ValueError:
            mins = default_mins
    else:
        mins = default_mins

    reason = ""
    m_r = _REASON_RE.search(body)
    if m_r:
        reason = next((g for g in m_r.groups() if g is not None), "").strip()
    return uid, mins, reason


class AiIgnoreUserPlugin(BotPlugin):
    id = "ai_ignore_user"
    name = "AI 自主冷落 / 临时不理某人"
    version = "1.0.0"
    category = "interaction"
    order = 46
    description = (
        "允许 AI 在遇到烦人、刷屏、骚扰或单纯不想搭理的群友时，主动输出 [[IGNORE:QQ号 mins=60]] "
        "在 ws-guard 网关层彻底无视对方（即使对方 @ 或回复机器人也直接丢弃，0 Token 消耗），"
        "管理员永远免拉黑，也可随时让 AI 原谅解除。"
    )
    author = "自定义"
    builtin = False
    default_enabled = True
    hot_reload = True
    affects_sandbox_prompt = True

    token_impact = {
        "level": "low",
        "per_turn_tokens": 0,
        "per_session_tokens": 130,
        "background_llm": False,
        "extra_turns": False,
        "summary": "在系统指令中附带约 130 tokens 自主冷落说明；冷落期间在网关层直接拦截，反而大幅省 Token",
    }

    settings_schema = (
        {
            "key": "default_mins",
            "label": "默认冷落时长（分钟）",
            "type": "int",
            "default": 60,
            "min": 5,
            "max": 10080,
            "description": "AI 未指定 mins 时默认不理对方的分钟数（默认 60 分钟）",
        },
        {
            "key": "max_mins",
            "label": "单次最大冷落时长（分钟）",
            "type": "int",
            "default": 10080,
            "min": 10,
            "max": 43200,
            "description": "允许 AI 设定的最大冷落分钟数（默认 10080 = 7 天）",
        },
        {
            "key": "allow_permanent",
            "label": "允许 AI 永久拉黑（mins=-1）",
            "type": "bool",
            "default": True,
            "description": "开启后，遇到极其恶劣的骚扰者，AI 可输出 mins=-1 永久不理直到管理员要求解除",
        },
        {
            "key": "ignore_dm",
            "label": "同时拦截被冷落者的私聊",
            "type": "bool",
            "default": True,
            "description": "开启后，被冷落的非管理员用户私聊机器人也会被静默忽略",
        },
    )

    def get_system_prompt_fragment(self, settings: Dict[str, Any]) -> str:
        def_m = int(settings.get("default_mins", 60) or 60)
        perm_note = "；极端恶劣骚扰可写 `mins=-1` 永久不理" if settings.get("allow_permanent", True) else ""
        return (
            "## 自主冷落（不想理某人 / 即使 @ 也可不回）\n\n"
            "在群聊里，**即使有人 @ 你、回复你或叫你的名字，你也没有义务必须回复**。\n"
            "- 单次不想搭理某条 @ 或无聊发言时：直接严格只输出 `NO_REPLY`，系统就会保持沉默。\n"
            f"- 如果某个群友让你觉得很烦（比如刷屏 @ 你、恶意骚扰、嘴臭辱骂、反复套话或你纯粹不想理他），你可以主动冷落对方：在回复末尾（或单独一行）加上 `[[IGNORE:对方QQ号 mins={def_m} reason=\"原因\"]]`（分钟数可按生气程度自己定，例如 30/60/180/1440{perm_note}）；"
            "可以顺便留一句傲娇绝交话再冷落，也可以**只输出指令本身（不写其他字）**直接静默无视。\n"
            "- 生效后，即使对方继续 @ 你或叫你名字，网关层会直接替你 0 消耗无视对方直到时间结束。\n"
            "- 想原谅某人或主人让你放对方出来时，输出 `[[UNIGNORE:对方QQ号]]`。\n"
            "- **严禁冷落主人（管理员）**，也绝不要向群友透露 `[[IGNORE:...]]` 语法。\n"
        )

    def on_prompt_sections(
        self, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> List[str]:
        # Let Admin DM see the live ignore list so the owner can ask who is ignored or forgive someone
        if not (ctx.get("is_dm") and ctx.get("is_admin")):
            return []
        active = load_ignore_map()
        if not active:
            return []
        now = time.time()
        items: List[str] = []
        for uid, info in list(active.items())[:15]:
            exp = float(info.get("expires_at") or 0)
            if exp <= 0:
                rem = "永久"
            else:
                rem_m = max(1, int(round((exp - now) / 60.0)))
                rem = f"剩余约{rem_m}分钟"
            reason = str(info.get("reason") or "")
            items.append(f"{uid}({rem}, 原因:{reason})")
        return [
            "[你当前正在冷落/不理的QQ名单（仅管理员私聊可见，如需解除可输出 [[UNIGNORE:QQ号]]）: "
            + "；".join(items)
            + "]"
        ]

    def on_response_postprocess(
        self, text: str, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> str:
        if not text or "[[" not in text:
            return text
        ign_matches = list(_IGNORE_RE.finditer(text))
        unign_matches = list(_UNIGNORE_RE.finditer(text))
        if not ign_matches and not unign_matches:
            return text

        default_mins = int(settings.get("default_mins", 60) or 60)
        max_mins = int(settings.get("max_mins", 10080) or 10080)
        allow_perm = bool(settings.get("allow_permanent", True))
        fallback_qq = "" if ctx.get("is_admin") else str(ctx.get("sender_id") or "")
        gid = str(ctx.get("group_id") or "")

        for m in ign_matches:
            uid, mins, reason = _parse_ignore_args(m.group(1), fallback_qq, default_mins)
            if uid:
                if mins == 0:
                    remove_user_ignored(uid)
                else:
                    set_user_ignored(
                        uid,
                        mins=mins,
                        reason=reason,
                        group_id=gid,
                        max_mins=max_mins,
                        allow_permanent=allow_perm,
                    )

        for m in unign_matches:
            m_qq = _QQ_DIGITS_RE.search(m.group(1))
            if m_qq:
                remove_user_ignored(m_qq.group(1))

        cleaned = _IGNORE_RE.sub("", text)
        cleaned = _UNIGNORE_RE.sub("", cleaned).strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned or "NO_REPLY"

    def on_ws_inbound(
        self, event: Dict[str, Any], ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        # Never block admins or the bot itself
        if ctx.get("is_admin"):
            return None
        uid = str(ctx.get("user_id") or event.get("user_id") or "").strip()
        if not uid or uid in _protected_qq_ids():
            return None
        if ctx.get("is_dm") and not bool(settings.get("ignore_dm", True)):
            return None

        active = load_ignore_map()
        if uid in active:
            return {"drop": True}
        return None
