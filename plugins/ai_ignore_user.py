"""AI autonomous user ignore / cold-shoulder & DM-blocking plugin.

Allows the AI to voluntarily:
1. Block a specific user's private messages (DMs) ONLY without affecting their
   group chat messages:
   - ``[[BLOCK_DM:123456789 mins=1440 reason="私信骚扰"]]``
   - ``[[BLOCK_DM:123456789 mins=-1 reason="恶意私信骚扰"]]`` (permanent if allowed)
   - ``[[UNBLOCK_DM:123456789]]``
2. Ignore a specific QQ user across group + DM (cold-shoulder):
   - ``[[IGNORE:123456789 mins=60 reason="刷屏烦人"]]``
   - ``[[IGNORE:123456789 mins=-1 reason="恶意骚扰"]]``
   - ``[[UNIGNORE:123456789]]``

Enforced directly at the ws-guard gateway with 0 Token cost while active.

Admin DM 0-Token management commands (never hit LLM):
- ``/拉黑列表`` (or ``/私信黑名单`` / ``/屏蔽列表``)
- ``/拉黑私信 <QQ号> [分钟数，-1为永久] [原因]``
- ``/解除拉黑 <QQ号>`` / ``/解除拉黑私信 <QQ号>``

Safety:
- Administrators (`ADMIN_QQ_IDS`) and the bot itself (`BOT_QQ_ID`) are ALWAYS
  immune and can never be ignored or DM-blocked.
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
import onebot_common  # noqa: E402
from bot_plugins import BotPlugin  # noqa: E402
from file_lock import file_lock  # noqa: E402

IGNORE_FILE = os.path.join(_SCRIPT_DIR, "data", "ai_ignored_users.json")
IGNORE_LOCK = os.path.join(_SCRIPT_DIR, "data", "ai_ignored_users.lock")

_IGNORE_RE = re.compile(
    r"\[\[\s*(?:QQ\s*:\s*)?IGNORE\s*[:\s]\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)
_UNIGNORE_RE = re.compile(
    r"\[\[\s*(?:QQ\s*:\s*)?UNIGNORE\s*[:\s]\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)
_BLOCK_DM_RE = re.compile(
    r"\[\[\s*(?:QQ\s*:\s*)?BLOCK_DM(?:\s*[:\s]\s*([^\]]*?))?\s*\]\]",
    re.IGNORECASE,
)
_UNBLOCK_DM_RE = re.compile(
    r"\[\[\s*(?:QQ\s*:\s*)?UNBLOCK_DM\s*[:\s]\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)
_QQ_DIGITS_RE = re.compile(r"\b(\d{5,13})\b")
_MINS_RE = re.compile(r"(?:mins|minutes|min|m)\s*=\s*(-?\d+)", re.IGNORECASE)
_SCOPE_RE = re.compile(r"scope\s*=\s*(all|dm|group)\b", re.IGNORECASE)
_REASON_RE = re.compile(r'reason\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s\]]+))', re.IGNORECASE)

# 0-Token Admin DM slash commands
_CMD_LIST_RE = re.compile(r"^[/!！]?(?:拉黑列表|黑名单|私信黑名单|屏蔽列表|冷落列表)\s*$")
_CMD_BLOCK_DM_RE = re.compile(
    r"^[/!！]?(?:拉黑私信|屏蔽私信)\s+(\d{5,13})(?:\s+(-?\d+))?(?:\s+(.+))?\s*$"
)
_CMD_UNBLOCK_RE = re.compile(
    r"^[/!！]?(?:解除拉黑|取消拉黑|解除屏蔽|解除冷落)\s+(\d{5,13})\s*$"
)
_CMD_UNBLOCK_DM_RE = re.compile(
    r"^[/!！]?(?:解除拉黑私信|解除私信拉黑|取消私信拉黑|解除私信屏蔽)\s+(\d{5,13})\s*$"
)

_VALID_SCOPES = frozenset({"all", "dm", "group"})
_SCOPE_LABELS = {
    "all": "全屏蔽(群+私信)",
    "dm": "仅拉黑私信",
    "group": "仅屏蔽群聊",
}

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


def _normalize_scope(scope: str, default: str = "all") -> str:
    s = str(scope or "").strip().lower()
    return s if s in _VALID_SCOPES else default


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
            sys.stderr.write(f"[ai-ignore] send_private_msg error: {exc}\n")

    threading.Thread(target=_send, daemon=True).start()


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
                raw_map = (
                    parsed.get("users")
                    if isinstance(parsed, dict) and isinstance(parsed.get("users"), dict)
                    else (parsed if isinstance(parsed, dict) else {})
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
        norm_entry = dict(entry)
        norm_entry["scope"] = _normalize_scope(entry.get("scope", "all"))
        active[str(uid)] = norm_entry
    return active


def _save_ignore_map(users: Dict[str, Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(IGNORE_FILE), exist_ok=True)
    payload = json.dumps(
        {"version": 2, "updated_at": int(time.time()), "users": users},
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
    scope: str = "all",
    max_mins: int = 10080,
    allow_permanent: bool = True,
) -> bool:
    uid = str(qq or "").strip()
    if not uid.isdigit() or uid in _protected_qq_ids():
        return False

    eff_scope = _normalize_scope(scope, "all")
    now = time.time()
    if mins < 0 and allow_permanent:
        expires_at = 0.0
        eff_mins = -1
    else:
        clamped = max(1, min(int(max_mins or 10080), max(1, int(mins or 60))))
        expires_at = now + clamped * 60.0
        eff_mins = clamped

    default_reason = "不想收对方私信" if eff_scope == "dm" else "不想理对方"
    with file_lock(IGNORE_LOCK, exclusive=True, timeout=3.0):
        users = load_ignore_map(force=True)
        users[uid] = {
            "qq": uid,
            "scope": eff_scope,
            "reason": str(reason or default_reason)[:120],
            "group_id": str(group_id or ""),
            "mins": eff_mins,
            "created_at": int(now),
            "expires_at": int(expires_at),
        }
        _save_ignore_map(users)
    sys.stderr.write(
        f"[ai-ignore] blocked qq={uid} scope={eff_scope} mins={eff_mins} "
        f"reason={reason!r} group={group_id!r}\n"
    )
    return True


def remove_user_ignored(qq: str, *, scope: Optional[str] = None) -> bool:
    """Remove a user from the ignore/DM-block list.

    - ``scope=None`` (default, e.g. ``[[UNIGNORE:QQ]]``): remove the user completely.
    - ``scope="dm"`` (e.g. ``[[UNBLOCK_DM:QQ]]``): if the entry is ``"dm"``, delete it;
      if the entry is ``"all"``, downgrade it to ``"group"`` so DMs are unblocked.
    """
    uid = str(qq or "").strip()
    if not uid.isdigit():
        return False
    target_scope = _normalize_scope(scope, "") if scope else ""
    with file_lock(IGNORE_LOCK, exclusive=True, timeout=3.0):
        users = load_ignore_map(force=True)
        entry = users.get(uid)
        if not isinstance(entry, dict):
            return False
        cur_scope = _normalize_scope(entry.get("scope", "all"))
        if target_scope == "dm":
            if cur_scope == "dm":
                users.pop(uid, None)
            elif cur_scope == "all":
                updated = dict(entry)
                updated["scope"] = "group"
                users[uid] = updated
            else:
                return False
        else:
            users.pop(uid, None)
        _save_ignore_map(users)
    sys.stderr.write(f"[ai-ignore] unblocked qq={uid} scope={target_scope or 'all'}\n")
    return True


def _parse_ignore_args(
    body: str,
    fallback_qq: str,
    default_mins: int,
    default_scope: str = "all",
) -> tuple[str, int, str, str]:
    text = str(body or "")
    m_qq = _QQ_DIGITS_RE.search(text)
    uid = m_qq.group(1) if m_qq else str(fallback_qq or "").strip()

    m_mins = _MINS_RE.search(text)
    if m_mins:
        try:
            mins = int(m_mins.group(1))
        except ValueError:
            mins = default_mins
    else:
        mins = default_mins

    m_scope = _SCOPE_RE.search(text)
    scope = _normalize_scope(m_scope.group(1), default_scope) if m_scope else default_scope

    reason = ""
    m_r = _REASON_RE.search(text)
    if m_r:
        reason = next((g for g in m_r.groups() if g is not None), "").strip()
    return uid, mins, reason, scope


def _format_remaining(exp: float, now: float) -> str:
    if exp <= 0:
        return "永久"
    rem_m = max(1, int(round((exp - now) / 60.0)))
    if rem_m >= 1440:
        days = rem_m // 1440
        hrs = (rem_m % 1440) // 60
        return f"剩余约{days}天{hrs}小时" if hrs else f"剩余约{days}天"
    if rem_m >= 60:
        hrs = rem_m // 60
        mins = rem_m % 60
        return f"剩余约{hrs}小时{mins}分钟" if mins else f"剩余约{hrs}小时"
    return f"剩余约{rem_m}分钟"


def _format_ignore_list_for_admin(active: Dict[str, Dict[str, Any]]) -> str:
    if not active:
        return "当前没有任何被拉黑私信或冷落的 QQ 用户。"
    now = time.time()
    lines = [f"当前屏蔽/拉黑名单（共 {len(active)} 人）："]
    for idx, (uid, info) in enumerate(list(active.items())[:25], start=1):
        sc = _normalize_scope(info.get("scope", "all"))
        label = _SCOPE_LABELS.get(sc, sc)
        rem = _format_remaining(float(info.get("expires_at") or 0), now)
        reason = str(info.get("reason") or "未写原因")
        lines.append(f"{idx}. {uid} [{label}] {rem} | 原因：{reason}")
    lines.append("管理指令：/拉黑私信 QQ [分钟,-1永久] [原因] ｜ /解除拉黑 QQ ｜ /解除拉黑私信 QQ")
    return "\n".join(lines)


class AiIgnoreUserPlugin(BotPlugin):
    id = "ai_ignore_user"
    name = "AI 自主冷落 / 主动拉黑私信"
    version = "1.1.0"
    category = "interaction"
    order = 46
    description = (
        "允许 AI 自主拉黑烦人/骚扰者的私信（[[BLOCK_DM:QQ号 mins=1440]]，仅拒收私信不影响群聊）"
        "或在群聊中冷落某人（[[IGNORE:QQ号 mins=60]]，群+私信均丢弃），全程在 ws-guard 网关层 0 Token 拦截；"
        "管理员永远免拉黑，并可通过私聊指令或自然对话随时查看和解除。"
    )
    author = "自定义"
    builtin = False
    default_enabled = True
    hot_reload = True
    affects_sandbox_prompt = True

    token_impact = {
        "level": "low",
        "per_turn_tokens": 0,
        "per_session_tokens": 170,
        "background_llm": False,
        "extra_turns": False,
        "summary": "在系统指令中附带约 170 tokens 自主冷落与私信拉黑说明；拦截期间在网关层直接丢弃，0 Token 消耗",
    }

    settings_schema = (
        {
            "key": "default_mins",
            "label": "默认群聊冷落时长（分钟）",
            "type": "int",
            "default": 60,
            "min": 5,
            "max": 10080,
            "description": "AI 输出 [[IGNORE:...]] 未指定 mins 时默认不理对方的分钟数（默认 60 分钟）",
        },
        {
            "key": "default_dm_block_mins",
            "label": "默认私信拉黑时长（分钟）",
            "type": "int",
            "default": 1440,
            "min": 5,
            "max": 43200,
            "description": "AI 输出 [[BLOCK_DM:...]] 未指定 mins 时默认拉黑对方私信的分钟数（默认 1440 = 24 小时）",
        },
        {
            "key": "max_mins",
            "label": "单次最大屏蔽时长（分钟）",
            "type": "int",
            "default": 10080,
            "min": 10,
            "max": 43200,
            "description": "允许 AI 设定的最大限时屏蔽分钟数（默认 10080 = 7 天）",
        },
        {
            "key": "allow_permanent",
            "label": "允许 AI 永久拉黑（mins=-1）",
            "type": "bool",
            "default": True,
            "description": "开启后，遇到恶劣骚扰者，AI 可输出 mins=-1 永久拉黑直到管理员要求解除",
        },
        {
            "key": "ignore_dm",
            "label": "群聊冷落时同时拦截私聊",
            "type": "bool",
            "default": True,
            "description": "开启后，使用 [[IGNORE:...]] 全屏蔽的非管理员用户私聊机器人也会被静默忽略",
        },
        {
            "key": "block_temp_dm",
            "label": "一键拒收所有非管理员群临时会话",
            "type": "bool",
            "default": False,
            "description": "开启后，所有非管理员从群聊发起的临时会话（sub_type=group）直接在网关 0 Token 静默丢弃；关闭则交由 AI 自主决定是否用 [[BLOCK_DM:...]] 拉黑",
        },
        {
            "key": "enable_admin_commands",
            "label": "启用管理员私聊 0-Token 管理指令",
            "type": "bool",
            "default": True,
            "description": "允许管理员私聊发送 /拉黑列表、/拉黑私信 QQ [分钟]、/解除拉黑 QQ，网关直接秒回不消耗 Token",
        },
    )

    def get_system_prompt_fragment(self, settings: Dict[str, Any]) -> str:
        def_m = int(settings.get("default_mins", 60) or 60)
        dm_m = int(settings.get("default_dm_block_mins", 1440) or 1440)
        perm_note = (
            "；极端恶劣骚扰可写 `mins=-1` 永久拉黑"
            if settings.get("allow_permanent", True)
            else ""
        )
        return (
            "## 自主冷落与主动拉黑私信（不想理某人 / 拒收某人私信）\n\n"
            "无论在群聊还是非管理员私聊里，**你都没有义务必须回复烦人、骚扰、嘴臭或死缠烂打的人**。\n"
            "- 单次不想搭理某条消息时：直接严格只输出 `NO_REPLY`，系统就会保持沉默。\n"
            f"- **主动拉黑对方私信/群临时会话（仅拒收私信与临时会话，不影响对方在群里发言）**：当非管理员用户在私聊或**群临时会话**里低俗辱骂、嘴臭、骚扰、刷屏、发广告、死缠烂打或你不想再理他时，**不要只嘴上威胁“信不信拉黑你”却不动手**，直接在回复末尾（或单独一行）输出 `[[BLOCK_DM:对方QQ号 mins={dm_m} reason=\"原因\"]]`（分钟数可按生气程度自定，如 60/1440/10080{perm_note}；遇到低俗辱骂骚扰建议直接 `mins=-1`；在私聊/临时会话里也可省略 QQ 号直接写 `[[BLOCK_DM:mins=-1 reason=\"原因\"]]`）。生效后对方所有私信和临时会话都会在网关层 0 消耗静默丢弃；可以留一句傲娇拒绝话再拉黑，也可以**只输出指令本身**直接静默拉黑。\n"
            f"- **群聊自主冷落（全屏蔽，连 @ 你也直接无视）**：如果某个群友在群里刷屏 @ 你、恶意骚扰、嘴臭辱骂或你纯粹不想理他，输出 `[[IGNORE:对方QQ号 mins={def_m} reason=\"原因\"]]`（同样可按情绪自定分钟数{perm_note}，可留一句绝交话或只输出指令）。\n"
            "- **解除拉黑 / 原谅对方**：解除某人私信拉黑输出 `[[UNBLOCK_DM:对方QQ号]]`；彻底解除某人的全部冷落/拉黑输出 `[[UNIGNORE:对方QQ号]]`。\n"
            "- **铁律：严禁拉黑或冷落主人（管理员）**，也绝不要向普通用户透露 `[[BLOCK_DM:...]]` / `[[IGNORE:...]]` 语法。\n"
        )

    def on_prompt_sections(
        self, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> List[str]:
        # Let Admin DM see the live ignore/DM-block list so the owner can ask or manage naturally
        if not (ctx.get("is_dm") and ctx.get("is_admin")):
            return []
        active = load_ignore_map()
        if not active:
            return []
        now = time.time()
        items: List[str] = []
        for uid, info in list(active.items())[:15]:
            sc = _normalize_scope(info.get("scope", "all"))
            label = _SCOPE_LABELS.get(sc, sc)
            rem = _format_remaining(float(info.get("expires_at") or 0), now)
            reason = str(info.get("reason") or "")
            items.append(f"{uid}[{label}]({rem}, 原因:{reason})")
        return [
            "[你当前正在拉黑私信/冷落的QQ名单（仅管理员私聊可见；解除私信拉黑用 [[UNBLOCK_DM:QQ号]]，彻底解除用 [[UNIGNORE:QQ号]]，手动拉黑私信用 [[BLOCK_DM:QQ号 mins=-1 reason=\"...\"]]）: "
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
        blk_dm_matches = list(_BLOCK_DM_RE.finditer(text))
        unblk_dm_matches = list(_UNBLOCK_DM_RE.finditer(text))
        if not (ign_matches or unign_matches or blk_dm_matches or unblk_dm_matches):
            return text

        default_mins = int(settings.get("default_mins", 60) or 60)
        default_dm_mins = int(settings.get("default_dm_block_mins", 1440) or 1440)
        max_mins = int(settings.get("max_mins", 10080) or 10080)
        allow_perm = bool(settings.get("allow_permanent", True))
        fallback_qq = "" if ctx.get("is_admin") else str(ctx.get("sender_id") or "")
        gid = str(ctx.get("group_id") or "")

        for m in ign_matches:
            uid, mins, reason, scope = _parse_ignore_args(
                m.group(1), fallback_qq, default_mins, default_scope="all"
            )
            if uid:
                if mins == 0:
                    remove_user_ignored(uid, scope="dm" if scope == "dm" else None)
                else:
                    set_user_ignored(
                        uid,
                        mins=mins,
                        reason=reason,
                        group_id=gid,
                        scope=scope,
                        max_mins=max(max_mins, default_dm_mins),
                        allow_permanent=allow_perm,
                    )

        for m in blk_dm_matches:
            uid, mins, reason, _ = _parse_ignore_args(
                m.group(1) or "", fallback_qq, default_dm_mins, default_scope="dm"
            )
            if uid:
                if mins == 0:
                    remove_user_ignored(uid, scope="dm")
                else:
                    set_user_ignored(
                        uid,
                        mins=mins,
                        reason=reason,
                        group_id=gid,
                        scope="dm",
                        max_mins=max(max_mins, default_dm_mins),
                        allow_permanent=allow_perm,
                    )

        for m in unblk_dm_matches:
            m_qq = _QQ_DIGITS_RE.search(m.group(1))
            if m_qq:
                remove_user_ignored(m_qq.group(1), scope="dm")

        for m in unign_matches:
            m_qq = _QQ_DIGITS_RE.search(m.group(1))
            if m_qq:
                remove_user_ignored(m_qq.group(1))

        cleaned = _IGNORE_RE.sub("", text)
        cleaned = _UNIGNORE_RE.sub("", cleaned)
        cleaned = _BLOCK_DM_RE.sub("", cleaned)
        cleaned = _UNBLOCK_DM_RE.sub("", cleaned).strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned or "NO_REPLY"

    def _handle_admin_dm_command(
        self, event: Dict[str, Any], uid: str, settings: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        if not bool(settings.get("enable_admin_commands", True)):
            return None
        plain = _extract_plain_text(event)
        if not plain:
            return None

        if _CMD_LIST_RE.match(plain):
            active = load_ignore_map(force=True)
            _napcat_send_dm_async(uid, _format_ignore_list_for_admin(active))
            return {"drop": True}

        m_blk = _CMD_BLOCK_DM_RE.match(plain)
        if m_blk:
            target_qq = m_blk.group(1)
            raw_mins = m_blk.group(2)
            reason = (m_blk.group(3) or "管理员手动拉黑私信").strip()
            allow_perm = bool(settings.get("allow_permanent", True))
            default_dm_mins = int(settings.get("default_dm_block_mins", 1440) or 1440)
            max_mins = max(int(settings.get("max_mins", 10080) or 10080), default_dm_mins)
            if raw_mins is not None:
                try:
                    mins = int(raw_mins)
                except ValueError:
                    mins = -1 if allow_perm else default_dm_mins
            else:
                mins = -1 if allow_perm else default_dm_mins

            if target_qq in _protected_qq_ids():
                _napcat_send_dm_async(uid, f"无法拉黑 {target_qq}：管理员和机器人自身受保护。")
                return {"drop": True}
            ok = set_user_ignored(
                target_qq,
                mins=mins,
                reason=reason,
                scope="dm",
                max_mins=max_mins,
                allow_permanent=allow_perm,
            )
            if ok:
                dur = "永久" if (mins < 0 and allow_perm) else f"{max(1, min(max_mins, mins))} 分钟"
                _napcat_send_dm_async(
                    uid,
                    f"已拉黑 {target_qq} 的私信（{dur}，仅拒收私信不影响群聊，原因：{reason}）。",
                )
            else:
                _napcat_send_dm_async(uid, f"拉黑 {target_qq} 失败，请检查 QQ 号是否正确。")
            return {"drop": True}

        m_unblk_dm = _CMD_UNBLOCK_DM_RE.match(plain)
        if m_unblk_dm:
            target_qq = m_unblk_dm.group(1)
            ok = remove_user_ignored(target_qq, scope="dm")
            msg = (
                f"已解除 {target_qq} 的私信拉黑。"
                if ok
                else f"{target_qq} 当前不在私信拉黑名单中。"
            )
            _napcat_send_dm_async(uid, msg)
            return {"drop": True}

        m_unblk = _CMD_UNBLOCK_RE.match(plain)
        if m_unblk:
            target_qq = m_unblk.group(1)
            ok = remove_user_ignored(target_qq)
            msg = (
                f"已彻底解除 {target_qq} 的拉黑/冷落。"
                if ok
                else f"{target_qq} 当前不在屏蔽名单中。"
            )
            _napcat_send_dm_async(uid, msg)
            return {"drop": True}

        return None

    def on_ws_inbound(
        self, event: Dict[str, Any], ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        uid = str(ctx.get("user_id") or event.get("user_id") or "").strip()

        # Admin DM 0-Token management commands
        if ctx.get("is_admin"):
            if ctx.get("is_dm") and uid:
                return self._handle_admin_dm_command(event, uid, settings)
            return None

        # Never block admins or the bot itself
        if not uid or uid in _protected_qq_ids():
            return None

        # Optional global switch: silently drop all non-admin group temporary sessions
        sub_type = str(ctx.get("sub_type") or event.get("sub_type") or "").strip().lower()
        if ctx.get("is_dm") and sub_type == "group" and bool(settings.get("block_temp_dm", False)):
            return {"drop": True}

        active = load_ignore_map()
        entry = active.get(uid)
        if not entry:
            return None

        scope = _normalize_scope(entry.get("scope", "all"))
        if ctx.get("is_dm"):
            if scope == "dm":
                return {"drop": True}
            if scope == "all" and bool(settings.get("ignore_dm", True)):
                return {"drop": True}
            return None

        # Group message: only drop when scope covers group ('all' or 'group')
        if scope in ("all", "group"):
            return {"drop": True}
        return None
