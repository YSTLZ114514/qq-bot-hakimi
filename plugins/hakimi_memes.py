"""Hakimi (Gemini-chan) 64-sticker meme plugin powered by agy-meme.

Lets the bot send matching purple-haired Gemini catgirl (哈基米猫娘) stickers
in QQ group chats and DMs via compact inline tags `[[MEME:23]]` or `[[MEME:傲娇喷气]]`.

- Zero extra model calls, zero image-input token cost.
- Whitelisted lookup strictly against `workspace/memes/agy-meme/stickers_index.json`
  (100% immune to path traversal; safe for admin, member, and autonomous turns).
- Hot-reloadable toggle and cooldown settings in WebUI「插件管理」.
"""

from __future__ import annotations

import base64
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

from bot_plugins import BotPlugin  # noqa: E402
import onebot_common  # noqa: E402

MEME_DIR = os.path.join(_SCRIPT_DIR, "workspace", "memes", "agy-meme")
INDEX_FILE = os.path.join(MEME_DIR, "stickers_index.json")

_MEME_TAG_RE = re.compile(
    r"\[\[\s*(?:QQ:)?MEME\s*[:=]\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)

_CACHE_LOCK = threading.Lock()
_INDEX_CACHE: Dict[str, Any] = {
    "stat": None,
    "items": [],
    "by_id": {},
    "by_name": {},
    "catalog_line": "",
}
_COOLDOWN_LOCK = threading.Lock()
_LAST_SENT_BY_CHAT: Dict[str, float] = {}


def invalidate_cache() -> None:
    """Force the next index read to reload stickers_index.json from disk."""
    with _CACHE_LOCK:
        _INDEX_CACHE["stat"] = None
        _INDEX_CACHE["items"] = []
        _INDEX_CACHE["by_id"] = {}
        _INDEX_CACHE["by_name"] = {}
        _INDEX_CACHE["catalog_line"] = ""


def _load_index() -> Dict[str, Any]:
    with _CACHE_LOCK:
        try:
            st = os.stat(INDEX_FILE)
            stat_key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return _INDEX_CACHE
        if stat_key == _INDEX_CACHE["stat"] and _INDEX_CACHE["items"]:
            return _INDEX_CACHE
        try:
            with open(INDEX_FILE, "r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
        except Exception:
            return _INDEX_CACHE
        if not isinstance(raw, list):
            return _INDEX_CACHE

        items: List[Dict[str, str]] = []
        by_id: Dict[str, Dict[str, str]] = {}
        by_name: Dict[str, Dict[str, str]] = {}
        pairs: List[str] = []

        for entry in raw:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("id") or "").strip()
            name = str(entry.get("name") or "").strip()
            fname = os.path.basename(str(entry.get("filename") or "").strip())
            if not sid or not name or not fname:
                continue
            full_path = os.path.join(MEME_DIR, fname)
            if not os.path.isfile(full_path):
                continue
            rec = {
                "id": sid,
                "name": name,
                "keywords": str(entry.get("keywords") or "").strip(),
                "category": str(entry.get("category") or "").strip(),
                "filename": fname,
                "path": full_path,
            }
            items.append(rec)
            by_id[sid] = rec
            by_id[sid.lstrip("0") or "0"] = rec
            by_name[name] = rec
            pairs.append(f"{sid}{name}")

        _INDEX_CACHE["stat"] = stat_key
        _INDEX_CACHE["items"] = items
        _INDEX_CACHE["by_id"] = by_id
        _INDEX_CACHE["by_name"] = by_name
        _INDEX_CACHE["catalog_line"] = " ".join(pairs)
        return _INDEX_CACHE


def resolve_sticker(token: str) -> Optional[Dict[str, str]]:
    """Resolve a sticker by numeric ID, exact name, or keyword substring."""
    raw = str(token or "").strip().strip("\"'`")
    if not raw:
        return None
    # Allow `id=23` or `name=傲娇喷气`
    m_kv = re.match(r"^(?:id|name)\s*=\s*(.+)$", raw, re.IGNORECASE)
    if m_kv:
        raw = m_kv.group(1).strip().strip("\"'`")

    idx = _load_index()
    if raw in idx["by_id"]:
        return idx["by_id"][raw]
    m_num = re.match(r"^0*(\d{1,4})\b", raw)
    if m_num:
        num = m_num.group(1)
        if num in idx["by_id"]:
            return idx["by_id"][num]
    if raw in idx["by_name"]:
        return idx["by_name"][raw]
    # Substring match on name, then keywords
    for rec in idx["items"]:
        if raw in rec["name"] or rec["name"] in raw:
            return rec
    for rec in idx["items"]:
        if raw in rec["keywords"]:
            return rec
    return None


def _send_sticker_async(
    sticker: Dict[str, str],
    is_group: bool,
    group_id: str,
    sender_id: str,
    delay_secs: float,
) -> None:
    def _worker() -> None:
        if delay_secs > 0:
            time.sleep(delay_secs)
        try:
            with open(sticker["path"], "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
        except OSError as exc:
            sys.stderr.write(f"[hakimi-memes] read sticker failed: {exc}\n")
            return

        http_url = os.environ.get("NAPCAT_HTTP_URL", "http://127.0.0.1:3000").rstrip("/")
        token = os.environ.get("NAPCAT_TOKEN", "")
        seg = [{"type": "image", "data": {"file": f"base64://{b64}", "subType": 1}}]

        if is_group and group_id and str(group_id).isdigit():
            endpoint = "send_group_msg"
            payload = {"group_id": int(group_id), "message": seg}
        elif not is_group and sender_id and str(sender_id).isdigit():
            endpoint = "send_private_msg"
            payload = {"user_id": int(sender_id), "message": seg}
        else:
            return

        ok, _, err = onebot_common.napcat_api_post(
            http_url, token, endpoint, payload, timeout=10.0
        )
        if not ok:
            sys.stderr.write(
                f"[hakimi-memes] send sticker {sticker['id']}_{sticker['name']} failed: {err}\n"
            )

    threading.Thread(target=_worker, name="hakimi-meme-send", daemon=True).start()


class HakimiMemesPlugin(BotPlugin):
    id = "hakimi_memes"
    name = "哈基米专属表情包"
    version = "1.1.0"
    category = "interaction"
    order = 45
    description = (
        "内置 agy-meme 64 张紫色哈基米猫娘表情包，支持在 WebUI「表情包库」自由上传、编辑与删除自定义贴图；"
        "模型可在回复末尾附带 [[MEME:编号]] 自动发送对应贴图，零图片输入 Token 消耗。"
    )
    author = "agy-meme 移植"
    builtin = False
    default_enabled = True
    hot_reload = True
    affects_sandbox_prompt = True
    related_views = ("memes",)

    token_impact = {
        "level": "low",
        "per_turn_tokens": 0,
        "per_session_tokens": 380,
        "background_llm": False,
        "extra_turns": False,
        "summary": "在系统指令中附带 64 张哈基米表情目录（约 380 tokens，命中隐式缓存后几乎零成本）",
    }

    settings_schema = (
        {
            "key": "cooldown_secs",
            "label": "单群/私聊发表情冷却",
            "type": "int",
            "default": 120,
            "min": 0,
            "max": 3600,
            "description": "同一聊天两次发送哈基米表情包的最小间隔秒数（默认 120 秒，0 表示不冷却）",
        },
        {
            "key": "send_delay_ms",
            "label": "发图延迟（毫秒）",
            "type": "int",
            "default": 450,
            "min": 0,
            "max": 3000,
            "description": "文字消息发出后延迟多少毫秒发送表情包，让贴图自然跟在文字后面",
        },
        {
            "key": "allow_in_group",
            "label": "允许群聊发送表情包",
            "type": "bool",
            "default": True,
            "description": "开启后在群聊中也可发送哈基米表情包",
        },
        {
            "key": "allow_in_dm",
            "label": "允许私聊发送表情包",
            "type": "bool",
            "default": True,
            "description": "开启后在私聊中也可发送哈基米表情包",
        },
    )

    def get_system_prompt_fragment(self, settings: Dict[str, Any]) -> str:
        idx = _load_index()
        items = idx.get("items") or []
        catalog = idx.get("catalog_line") or ""
        if not catalog:
            return ""
        return (
            "## 哈基米专属表情包（agy-meme）\n\n"
            f"你拥有 {len(items)} 张专属表情包，平时聊天请**保持低频克制**——绝大多数（90%以上）日常聊天直接回纯文字即可，"
            "但在情绪特别强烈（如被主人夸害羞、彻底炸毛、笑到打滚、委屈）或**对方明确让你发表情包时**，"
            "请在回复末尾附带 1 个 `[[MEME:编号]]`（如 `[[MEME:23]]`）。"
            "系统会自动隐藏标记并发送贴图；绝不要向群友解释 `[[MEME:...]]` 语法。\n"
            f"可用表情编号：{catalog}\n"
        )

    def on_response_postprocess(
        self, text: str, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> str:
        if not text or "[[" not in text:
            return text
        matches = list(_MEME_TAG_RE.finditer(text))
        if not matches:
            return text

        cleaned = _MEME_TAG_RE.sub("", text).strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

        is_group = bool(ctx.get("is_group"))
        group_id = str(ctx.get("group_id") or "").strip()
        sender_id = str(ctx.get("sender_id") or "").strip()

        if is_group and not bool(settings.get("allow_in_group", True)):
            return cleaned
        if not is_group and not bool(settings.get("allow_in_dm", True)):
            return cleaned

        chat_key = f"g:{group_id}" if is_group else f"dm:{sender_id}"
        cooldown = max(0, int(settings.get("cooldown_secs", 120) or 0))
        delay_secs = max(0.0, float(settings.get("send_delay_ms", 450) or 0) / 1000.0)

        chosen = None
        for m in matches:
            chosen = resolve_sticker(m.group(1))
            if chosen is not None:
                break

        if chosen is not None:
            now = time.monotonic()
            can_send = True
            with _COOLDOWN_LOCK:
                last_ts = _LAST_SENT_BY_CHAT.get(chat_key, 0.0)
                if cooldown > 0 and last_ts > 0 and (now - last_ts) < cooldown:
                    can_send = False
                else:
                    _LAST_SENT_BY_CHAT[chat_key] = now
            if can_send:
                _send_sticker_async(
                    chosen,
                    is_group=is_group,
                    group_id=group_id,
                    sender_id=sender_id,
                    delay_secs=delay_secs if cleaned else 0.0,
                )

        return cleaned or "NO_REPLY"
