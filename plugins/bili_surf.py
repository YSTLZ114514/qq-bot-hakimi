"""Bilibili ("逛B站") Browsing, Video Link Parser & Group Share Plugin.

Features:
1. Automatically parses BV numbers and `b23.tv` short links sent in any QQ
   group or DM so the AI sees the real video title, UP, stats, and description.
2. Injects the bot's recent Bilibili browsing memory & configured account identity
   on-demand whenever Bilibili topics come up (0 extra tokens
   on unrelated conversations!).
3. Instant Admin DM commands:
   - ``/逛b站`` -> immediately browse Bilibili feeds with Flash-Lite and DM summary
   - ``/b站`` -> view recent watched videos & browsing status (0-token)
   - ``/分享b站`` -> immediately share the best unshared video to whitelisted groups
4. Scheduled background browsing (every 4 hours by default, ~$0.0005/run) and
   optional scheduled group sharing (toggleable in WebUI → 插件管理).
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
import onebot_common  # noqa: E402
from bot_plugins import BotPlugin  # noqa: E402

_CMD_BROWSE_RE = re.compile(r"^[/!！]?(?:逛b站|去逛b站|刷b站)\s*$", re.IGNORECASE)
_CMD_STATUS_RE = re.compile(r"^[/!！]?(?:b站|b站记忆|b站状态)\s*$", re.IGNORECASE)
_CMD_SHARE_RE = re.compile(r"^[/!！]?(?:分享b站|b站分享)\s*$", re.IGNORECASE)
_BILI_TOPIC_RE = re.compile(
    r"(?:b站|bilibili|哔哩哔哩|小破站|b23\.tv|\bBV[0-9A-Za-z]{10}\b|刷视频|看视频|动态|up主|评论|留言|足迹|回复了谁|回过谁)",
    re.IGNORECASE,
)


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


class BiliSurfPlugin(BotPlugin):
    id = "bili_surf"
    name = "逛 B 站与视频解析"
    category = "fun"
    description = (
        "复用你已登录的 B 站账号只读刷首页推荐与热门、用极低成本 Flash-Lite 记下看片笔记，"
        "群聊发 BV 号 / b23.tv 链接自动解析视频内容，支持 /逛b站 /b站 /分享b站 指令与定时群分享。"
    )
    default_enabled = True
    settings_schema = (
        {
            "key": "auto_browse",
            "type": "bool",
            "label": "定时后台逛 B 站（只读刷视频写笔记）",
            "default": True,
            "description": "白天活跃时段定时刷一次 B 站推荐与热门，用极便宜的 3.5-flash-lite 挑出好玩视频记入 B 站记忆。",
        },
        {
            "key": "browse_interval_hours",
            "type": "int",
            "label": "逛 B 站间隔（小时）",
            "default": 4,
            "min": 1,
            "max": 24,
            "description": "每隔几小时去逛一趟 B 站（默认 4 小时，仅 09:00-23:30 生效）。",
        },
        {
            "key": "auto_share_groups",
            "type": "bool",
            "label": "定时主动向白名单群分享 B 站视频",
            "default": False,
            "description": "开启后按下方时间点自动把高分新视频和短评发到白名单群；关闭时仅在你发 /分享b站 时手动分享。",
        },
        {
            "key": "share_times",
            "type": "str",
            "label": "定时分享时间点（逗号分隔 HH:MM）",
            "default": "12:30,18:30,21:30",
            "description": "开启定时分享后生效，例如 12:30,18:30,21:30。",
        },
        {
            "key": "share_min_score",
            "type": "int",
            "label": "主动分享最低评分（1-20）",
            "default": 14,
            "min": 10,
            "max": 20,
            "description": "只有 AI 给视频打分达到该分值才会被选中分享到群里。",
        },
        {
            "key": "parse_video_links",
            "type": "bool",
            "label": "自动解析群聊/私聊中的 BV 号与 b23.tv 链接",
            "default": True,
            "description": "群友发 B 站视频链接时自动读取标题、UP主、播放量和简介喂给 AI，聊天更懂梗。",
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

        if _CMD_STATUS_RE.match(text):
            def _bg_status(target_uid: str):
                try:
                    summary = bili_surf.format_bili_summary_for_admin()
                    _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": summary})
                except Exception as exc:
                    sys.stderr.write(f"[bili-surf] /b站 error: {exc}\n")
            threading.Thread(target=_bg_status, args=(uid,), daemon=True).start()
            return {"drop": True}

        if _CMD_BROWSE_RE.match(text):
            def _bg_browse(target_uid: str):
                try:
                    _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": "好哒主人~我去 B 站摸鱼逛一圈，几秒后回来汇报喵"})
                    res = bili_surf.run_browse_session(max_picks=3)
                    picks = res.get("picked") or []
                    if picks:
                        lines = [f"📺 逛完回来啦！这次刷到 {len(picks)} 个觉得挺有意思的视频："]
                        for it in picks:
                            lines.append(
                                f"• [{it['score']}分] {it['title']} ({it['bvid']})\n"
                                f"  {it['url']}\n"
                                f"  短评：{it['note']}"
                            )
                        lines.append("（发 /分享b站 可立刻挑最有趣的发到群里）")
                        reply = "\n".join(lines)
                    else:
                        reply = f"刚去逛了一圈，{res.get('note') or '没刷到特别对胃口的新视频喵'}"
                    _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": reply})
                except Exception as exc:
                    _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": f"逛 B 站出错了：{exc}"})

            threading.Thread(target=_bg_browse, args=(uid,), daemon=True).start()
            return {"drop": True}

        if _CMD_SHARE_RE.match(text):
            min_s = int(settings.get("share_min_score", 14) or 14)
            def _bg_share(target_uid: str):
                try:
                    res = bili_surf.pick_and_share_to_groups(_napcat_post, min_score=min_s)
                    if res.get("ok"):
                        v = res.get("video") or {}
                        msg = f"✅ 已向 {res.get('sent', 0)} 个白名单群分享：{v.get('title', '')} ({v.get('bvid', '')})"
                    else:
                        msg = f"未能分享：{res.get('error') or '未知原因'}"
                    _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
                except Exception as exc:
                    _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": f"分享 B 站视频失败：{exc}"})

            threading.Thread(target=_bg_share, args=(uid,), daemon=True).start()
            return {"drop": True}

        return None

    def on_prompt_sections(
        self, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> List[str]:
        user_text = str(ctx.get("user_text") or "")
        sections: List[str] = []

        # 1. Auto-parse BV / b23.tv links in current message
        if bool(settings.get("parse_video_links", True)) and user_text:
            bvids = bili_surf.extract_bvids_from_text(user_text, resolve_short=True)
            if bvids:
                vlines = ["[B站视频自动解析（真实公开信息，可直接据此聊天）]"]
                for bv in bvids:
                    info = bili_surf.fetch_video_info(bv)
                    if info:
                        desc_s = f"｜简介:{info['desc'][:120]}" if info.get("desc") else ""
                        vlines.append(
                            f"- [{info['bvid']}] 《{info['title']}》 UP主:{info['owner']}｜分区:{info['tname']}｜时长:{info['duration']}｜播放:{info['view']} 弹幕:{info['danmaku']} 评论:{info['reply']}{desc_s}"
                        )
                if len(vlines) > 1:
                    sections.append("\n".join(vlines))

        # 2. Inject Bilibili identity + watched history ONLY when Bilibili or configured Bilibili name is mentioned
        bili_mentioned = bool(user_text and _BILI_TOPIC_RE.search(user_text))
        if not bili_mentioned and user_text:
            try:
                acct_name = str(bili_surf.load_bili_account().get("name") or "").strip()
                if len(acct_name) >= 2 and acct_name in user_text:
                    bili_mentioned = True
            except Exception:
                pass
        if bili_mentioned:
            try:
                sec = bili_surf.build_bili_memory_prompt_section()
                if sec:
                    sections.append(sec)
            except Exception:
                pass

        return sections
