"""Owner Companion, Group Slang & Natural Closure Plugin.

Hooks into ws-guard & agy-acp-wrapper to provide:
1. Admin DM commands:
   - ``/早安`` -> trigger a morning greeting preview
   - ``/日记`` -> view latest diary (or ``/写日记`` to write one now)
   - ``/分享主人`` -> trigger an immediate proactive share/check-in
   - ``/黑话`` -> view learned group slang dictionary
   - ``/学黑话 词=含义`` -> add/update a group slang term
   - ``/b站足迹`` -> view Bilibili dynamics, past comments & received replies with direct URLs
2. Zero-waste keyword-triggered slang injection in `on_prompt_sections`.
3. Natural conversation closure hint in `on_prompt_sections` for pure ack/goodbye
   group messages (`嗯`/`好`/`晚安`/`拜拜`) so the AI wraps up smoothly without forcing replies.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from typing import Any, Dict, List

_SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bili_surf  # noqa: E402
import bot_env  # noqa: E402,F401
import companion  # noqa: E402
import onebot_common  # noqa: E402
from bot_plugins import BotPlugin  # noqa: E402

_CMD_MORNING_RE = re.compile(r"^[/!！]早安\s*$")
_CMD_NIGHT_RE = re.compile(r"^[/!！]晚安\s*$")
_CMD_DIARY_VIEW_RE = re.compile(r"^[/!！]?日记\s*$")
_CMD_DIARY_WRITE_RE = re.compile(r"^[/!！]?写日记\s*$")
_CMD_SHARE_OWNER_RE = re.compile(r"^[/!！]?(?:分享主人|主动分享)\s*$")
_CMD_SLANG_LIST_RE = re.compile(r"^[/!！]?黑话\s*$")
_CMD_SLANG_ADD_RE = re.compile(r"^[/!！]?学黑话\s+([^=＝:：]+)[=＝:：](.+)$")
_CMD_BILI_FOOTPRINTS_RE = re.compile(r"^[/!！]?(?:b站足迹|b站记录|b站评论|查评论)\s*$", re.IGNORECASE)
_CMD_BILI_COMMENT_RE = re.compile(r"^[/!！]?评论b站\s+(BV[0-9A-Za-z]{10})(?:\s+(.+))?$", re.IGNORECASE)


def _admin_qq_ids() -> set[str]:
    raw = os.environ.get("ADMIN_QQ_IDS", "")
    return {x.strip() for x in raw.split(",") if x.strip().isdigit()}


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


def _napcat_post(endpoint: str, payload: Dict[str, Any], timeout: float = 6.0):
    base = os.environ.get("NAPCAT_HTTP_URL", "http://127.0.0.1:3000").rstrip("/")
    token = os.environ.get("NAPCAT_TOKEN", "")
    return onebot_common.napcat_api_post(base, token, endpoint, payload, timeout=timeout)


class OwnerCompanionPlugin(BotPlugin):
    id = "owner_companion"
    name = "主动陪伴、日记与群黑话"
    category = "fun"
    description = (
        "搬运自 SurfCore：支持定时早晚安问候、主动向主人私聊分享 B 站视频/惦记问候、"
        "每晚心情小日记、群聊黑话词典与对话自然收尾（详细参数在左侧「陪伴与 B 站」页面调整）。"
    )
    default_enabled = True
    settings_schema = (
        {
            "key": "enable_slang_inject",
            "type": "bool",
            "label": "启用群聊黑话按需注入",
            "default": True,
            "description": "仅当聊天内容命中黑话词典里的词条时才注入解释（平时 0 额外 Token）。",
        },
        {
            "key": "enable_natural_closure",
            "type": "bool",
            "label": "启用群聊对话自然收尾检测",
            "default": True,
            "description": "群友发「嗯/好/晚安/拜拜」这类收尾词且无新问题时，引导 AI 自然收手不尬聊。",
        },
    )

    def on_ws_inbound(
        self, event: Dict[str, Any], ctx: Dict[str, Any], settings: Dict[str, Any]
    ):
        if not isinstance(event, dict) or event.get("post_type") != "message":
            return None
        uid = str(ctx.get("user_id") or event.get("user_id") or "").strip()
        is_dm = bool(ctx.get("is_dm")) or event.get("message_type") == "private"
        is_admin = bool(ctx.get("is_admin")) or (uid in _admin_qq_ids())
        if not (is_admin and is_dm):
            return None

        text = _extract_plain_text(event)
        if not text:
            return None

        if _CMD_MORNING_RE.match(text):
            def _bg():
                companion.send_morning_greeting(_napcat_post)
            threading.Thread(target=_bg, daemon=True).start()
            return {"drop": True}

        if _CMD_NIGHT_RE.match(text):
            def _bg():
                companion.send_night_greeting(_napcat_post)
            threading.Thread(target=_bg, daemon=True).start()
            return {"drop": True}

        if _CMD_DIARY_VIEW_RE.match(text):
            def _bg_view(target_uid: str):
                diaries = companion.load_diaries()
                if diaries:
                    d0 = diaries[0]
                    msg = f"📔 {d0.get('title', '小日记')}（{d0.get('created_at', '')}）\n{d0.get('content', '')}\n\n💡 发 /写日记 立刻写一篇今天的"
                else:
                    msg = "还没有日记呢，发 /写日记 我现在就写一篇喵~"
                _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
            threading.Thread(target=_bg_view, args=(uid,), daemon=True).start()
            return {"drop": True}

        if _CMD_DIARY_WRITE_RE.match(text):
            def _bg():
                companion.write_daily_diary(_napcat_post, push_dm=True)
            threading.Thread(target=_bg, daemon=True).start()
            return {"drop": True}

        if _CMD_SHARE_OWNER_RE.match(text):
            def _bg():
                companion.send_owner_proactive_share(_napcat_post)
            threading.Thread(target=_bg, daemon=True).start()
            return {"drop": True}

        if _CMD_SLANG_LIST_RE.match(text):
            def _bg_slang(target_uid: str):
                items = companion.load_slang()
                lines = [f"📖 群聊黑话词典（共 {len(items)} 条）："]
                for it in items[:15]:
                    lines.append(f"• {it['term']}：{it['meaning']}")
                lines.append("💡 发 /学黑话 词=含义 可随时教我新梗，或在 WebUI「陪伴与 B 站」管理")
                _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": "\n".join(lines)})
            threading.Thread(target=_bg_slang, args=(uid,), daemon=True).start()
            return {"drop": True}

        m_add = _CMD_SLANG_ADD_RE.match(text)
        if m_add:
            term_s, meaning_s = m_add.group(1), m_add.group(2)
            def _bg_add(target_uid: str, t: str, m: str):
                try:
                    entry = companion.add_slang(t, m)
                    msg = f"✅ 记住新黑话啦：{entry['term']} = {entry['meaning']} 喵~"
                except Exception as exc:
                    msg = f"没记住：{exc}"
                _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
            threading.Thread(target=_bg_add, args=(uid, term_s, meaning_s), daemon=True).start()
            return {"drop": True}

        if _CMD_BILI_FOOTPRINTS_RE.match(text):
            def _bg():
                try:
                    msg = bili_surf.format_footprints_for_admin()
                    _napcat_post("/send_private_msg", {"user_id": int(uid), "message": msg})
                except Exception as exc:
                    _napcat_post("/send_private_msg", {"user_id": int(uid), "message": f"查询 B 站足迹失败：{exc}"})
            threading.Thread(target=_bg, daemon=True).start()
            return {"drop": True}

        m_cmt = _CMD_BILI_COMMENT_RE.match(text)
        if m_cmt:
            bvid = m_cmt.group(1)
            custom_txt = (m_cmt.group(2) or "").strip()
            def _bg_cmt():
                try:
                    res = bili_surf.comment_on_video(bvid, custom_text=custom_txt, manual=True)
                    if res.get("ok"):
                        msg = (
                            f"✅ 已在《{res.get('title', bvid)}》发好评论啦~\n"
                            f"「{res.get('content', '')}」\n"
                            f"直达楼层：{res.get('url', '')}"
                        )
                    else:
                        msg = f"B 站发评论失败：{res.get('error') or '未知错误'}"
                    _napcat_post("/send_private_msg", {"user_id": int(uid), "message": msg})
                except Exception as exc:
                    _napcat_post("/send_private_msg", {"user_id": int(uid), "message": f"B 站发评论异常：{exc}"})
            threading.Thread(target=_bg_cmt, daemon=True).start()
            return {"drop": True}

        return None

    def on_prompt_sections(
        self, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> List[str]:
        user_text = str(ctx.get("user_text") or "")
        sections: List[str] = []

        # 1. Zero-waste keyword-triggered slang injection
        if user_text and bool(settings.get("enable_slang_inject", True)):
            cfg = companion.load_config()
            if cfg.get("slang_enabled", True):
                hits = companion.match_slang_for_text(user_text, limit=4)
                if hits:
                    lines = ["[群聊黑话释义（自然理解即可，不要背词典）]"]
                    for h in hits:
                        lines.append(f"- {h['term']}：{h['meaning']}")
                    sections.append("\n".join(lines))

        # 2. Natural conversation closure hint on non-addressed group acks/goodbyes
        if (
            ctx.get("is_group")
            and not ctx.get("directly_addressed")
            and bool(settings.get("enable_natural_closure", True))
        ):
            cfg = companion.load_config()
            if cfg.get("closure_enabled", True):
                reason = companion.is_natural_closure_message(user_text)
                if reason:
                    sections.append(
                        f"[对话自然收尾提示: 这句属于「{reason}」且没有新问题或请求，直接严格只输出 NO_REPLY 自然收尾即可，不用尬聊硬接]"
                    )

        return sections
