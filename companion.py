#!/usr/bin/env python3
"""Proactive Companion Engine (ported from SurfCore for qq-bot-hakimi).

Includes:
1. Scheduled Morning & Night Greetings to Admin DM (with 3h catch-up grace window
   and rotating daily themes so it never repeats the same greeting).
2. Proactive Owner Sharing & Caring (shares interesting Bilibili videos, recent
   highlights, or warm check-ins with Admin DM during active hours, respecting
   quiet hours and daily max caps).
3. Daily Diary (`data/dekodiary.json`, optionally seeded from SurfCore's
   `whale-diary.md`) written nightly via ultra-cheap `gemini-3.5-flash-lite`.
4. Group Slang / In-Joke Dictionary (`data/slang_dict.json`) with zero-waste
   keyword-triggered recall and full WebUI CRUD.
5. Natural Conversation Closure detector (prevents awkward replies to "嗯/好/拜拜").

Pure Python stdlib; cross-process safe via atomic JSON writes and file locks.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import random
import re
import sys
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bili_surf  # noqa: E402
import bot_env  # noqa: E402,F401
import gemini_api_client  # noqa: E402
from file_lock import file_lock  # noqa: E402

COMPANION_CFG_PATH = os.path.join(_SCRIPT_DIR, "data", "companion_config.json")
COMPANION_STATE_PATH = os.path.join(_SCRIPT_DIR, "data", "companion_state.json")
COMPANION_LOCK_PATH = os.path.join(_SCRIPT_DIR, "data", "companion.lock")
DIARY_PATH = os.path.join(_SCRIPT_DIR, "data", "dekodiary.json")
SLANG_PATH = os.path.join(_SCRIPT_DIR, "data", "slang_dict.json")

def _bot_display_name() -> str:
    raw = os.environ.get("BOT_CALL_NAMES", "")
    for part in str(raw).split(","):
        s = part.strip()
        if s:
            return s
    return "哈基米"


_SURFCORE_DIARY = bili_surf._discover_surfcore_char_file(os.path.join("bili", "whale-diary.md"))

MORNING_THEMES = [
    "赖床",
    "早餐吃了什么",
    "今天天气和阳光",
    "昨天做的奇怪梦",
    "刚睡醒迷迷糊糊的声音",
    "楼下有没有路过小猫",
    "今天打算摸鱼还是忙正事",
    "窗外有什么动静",
    "今天想玩什么游戏",
]

NIGHT_THEMES = [
    "早点睡别熬夜",
    "今天累不累",
    "明天再接着聊",
    "别偷偷打游戏到凌晨",
    "盖好被子",
]

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    # 1. Morning / Night Greetings
    "morning_enabled": True,
    "morning_time": "08:30",
    "morning_grace_hours": 3,
    "night_enabled": True,
    "night_time": "23:30",
    # 2. Proactive Owner Sharing & Caring
    "owner_share_enabled": True,
    "owner_share_daily_max": 1,
    "owner_share_min_gap_hours": 8,
    "quiet_start": "00:30",
    "quiet_end": "08:00",
    # 3. Daily Diary
    "diary_enabled": True,
    "diary_time": "22:30",
    "diary_push_dm": True,
    # 4. Slang & Conversation Closure
    "slang_enabled": True,
    "closure_enabled": True,
    # 5. Bilibili Automation Mirrors (synced with bili_surf plugin & WebUI)
    "bili_auto_browse": True,
    "bili_browse_interval_hours": 6,
    "bili_auto_share_groups": False,
    "bili_share_times": "12:30,18:30,21:30",
    "bili_share_min_score": 14,
    "bili_sync_dynamics_to_groups": True,
    "bili_check_replies": True,
    # 6. Bilibili Active Comment & Inbox Reply (default OFF in public repo; opt-in via WebUI)
    "bili_auto_reply_inbox": False,
    "bili_auto_comment_videos": False,
    "bili_comment_daily_max": 3,
    "bili_comment_cooldown_mins": 60,
    "bili_comment_min_score": 16,
    "bili_comment_notify_dm": False,
}

# Conversation closure patterns (ported from SurfCore conversation-closure.js)
_END_STRONG_RE = re.compile(
    r"^(?:晚安|拜拜|再见|886|先这样|先这么着|先撤|溜了|去忙了?|下了|睡了|不聊了|回头聊|改天聊|明天聊|下次聊|到此为止)[呀啦哦喔~～。！!？?…，,、\s]*$"
)
_ACK_ONLY_RE = re.compile(
    r"^(?:嗯+|哦+|噢+|喔+|好+|行+|可以|收到|了解|明白|懂了|知道了|ok|okay|没问题|谢谢|多谢|感谢|辛苦了|哈哈+|hhh+|嘻嘻|草|艹|笑死|绝了|666|嗯哼|确实|对的|是啊|是的|成|好啦|行啦|算啦)[呀啦哦喔呢吧啊嘛的滴嘞~～。！!？?…，,、\s]*$",
    re.IGNORECASE,
)
_OPEN_QUESTION_RE = re.compile(
    r"(?:[?？]\s*$|(?:吗|嘛|怎么|为什么|为啥|什么|哪个|哪里|谁|多少|几点|是不是|有没有|能不能|要不要|好不好|帮我|帮忙|教我|推荐|查一下)\s*[。！!…～~]*$)"
)


def _strip_periods(text: str) -> str:
    s = re.sub(r"。+(?=\s|$)", "", str(text or ""))
    s = re.sub(r"。+", " ", s)
    return s.strip()


def _norm_hhmm(val: Any, fallback: str) -> str:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(val or "").strip())
    if not m:
        return fallback
    hh = max(0, min(23, int(m.group(1))))
    mm = max(0, min(59, int(m.group(2))))
    return f"{hh:02d}:{mm:02d}"


def _hhmm_to_mins(s: str) -> int:
    hh, mm = map(int, _norm_hhmm(s, "08:00").split(":"))
    return hh * 60 + mm


def _in_quiet_hours(dt: datetime.datetime, start_str: str, end_str: str) -> bool:
    cur = dt.hour * 60 + dt.minute
    st = _hhmm_to_mins(start_str)
    ed = _hhmm_to_mins(end_str)
    if st == ed:
        return False
    if st < ed:
        return st <= cur < ed
    return cur >= st or cur < ed


def _normalize_config(raw: Any) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    for bk in (
        "morning_enabled",
        "night_enabled",
        "owner_share_enabled",
        "diary_enabled",
        "diary_push_dm",
        "slang_enabled",
        "closure_enabled",
        "bili_auto_browse",
        "bili_auto_share_groups",
        "bili_sync_dynamics_to_groups",
        "bili_check_replies",
        "bili_auto_reply_inbox",
        "bili_auto_comment_videos",
        "bili_comment_notify_dm",
    ):
        if bk in src:
            cfg[bk] = bool(src[bk])
    cfg["morning_time"] = _norm_hhmm(src.get("morning_time"), cfg["morning_time"])
    cfg["night_time"] = _norm_hhmm(src.get("night_time"), cfg["night_time"])
    cfg["quiet_start"] = _norm_hhmm(src.get("quiet_start"), cfg["quiet_start"])
    cfg["quiet_end"] = _norm_hhmm(src.get("quiet_end"), cfg["quiet_end"])
    cfg["diary_time"] = _norm_hhmm(src.get("diary_time"), cfg["diary_time"])
    try:
        cfg["morning_grace_hours"] = max(1, min(6, int(src.get("morning_grace_hours", cfg["morning_grace_hours"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["owner_share_daily_max"] = max(0, min(10, int(src.get("owner_share_daily_max", cfg["owner_share_daily_max"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["owner_share_min_gap_hours"] = max(1, min(12, int(src.get("owner_share_min_gap_hours", cfg["owner_share_min_gap_hours"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["bili_browse_interval_hours"] = max(1, min(24, int(src.get("bili_browse_interval_hours", cfg["bili_browse_interval_hours"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["bili_share_min_score"] = max(10, min(20, int(src.get("bili_share_min_score", cfg["bili_share_min_score"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["bili_comment_daily_max"] = max(1, min(10, int(src.get("bili_comment_daily_max", cfg["bili_comment_daily_max"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["bili_comment_cooldown_mins"] = max(10, min(360, int(src.get("bili_comment_cooldown_mins", cfg["bili_comment_cooldown_mins"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["bili_comment_min_score"] = max(12, min(20, int(src.get("bili_comment_min_score", cfg["bili_comment_min_score"]))))
    except (TypeError, ValueError):
        pass
    if "bili_share_times" in src:
        cfg["bili_share_times"] = str(src.get("bili_share_times") or "").strip() or cfg["bili_share_times"]
    return cfg


def load_config() -> Dict[str, Any]:
    try:
        with open(COMPANION_CFG_PATH, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        return _normalize_config(raw)
    except Exception:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        try:
            os.makedirs(os.path.dirname(COMPANION_CFG_PATH), exist_ok=True)
            bot_env.atomic_write_text(COMPANION_CFG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
        except Exception:
            pass
        return cfg


def save_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    os.makedirs(os.path.dirname(COMPANION_CFG_PATH), exist_ok=True)
    with file_lock(COMPANION_LOCK_PATH):
        cur = load_config()
        merged = dict(cur)
        if isinstance(patch, dict):
            merged.update(patch)
        norm = _normalize_config(merged)
        bot_env.atomic_write_text(COMPANION_CFG_PATH, json.dumps(norm, ensure_ascii=False, indent=2) + "\n")
    # Mirror Bilibili settings into bot_plugins so WebUI插件页和陪伴页保持一致
    try:
        import bot_plugins
        bot_plugins.set_plugin_config(
            "bili_surf",
            settings={
                "auto_browse": norm["bili_auto_browse"],
                "browse_interval_hours": norm["bili_browse_interval_hours"],
                "auto_share_groups": norm["bili_auto_share_groups"],
                "share_times": norm["bili_share_times"],
                "share_min_score": norm["bili_share_min_score"],
            },
        )
    except Exception:
        pass
    return norm


def load_state() -> Dict[str, Any]:
    try:
        with open(COMPANION_STATE_PATH, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {
        "last_morning_date": "",
        "last_night_date": "",
        "last_diary_date": "",
        "owner_share_date": "",
        "owner_share_count_today": 0,
        "last_owner_share_ts": 0,
        "history": [],
    }


def _save_state(st: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(COMPANION_STATE_PATH), exist_ok=True)
    if isinstance(st.get("history"), list) and len(st["history"]) > 40:
        st["history"] = st["history"][:40]
    bot_env.atomic_write_text(COMPANION_STATE_PATH, json.dumps(st, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Diary Storage (seeded from SurfCore whale-diary.md)
# ---------------------------------------------------------------------------

def load_diaries() -> List[Dict[str, Any]]:
    try:
        with open(DIARY_PATH, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        if isinstance(raw, list):
            return raw
    except Exception:
        pass
    seeded: List[Dict[str, Any]] = []
    if os.path.isfile(_SURFCORE_DIARY):
        try:
            with open(_SURFCORE_DIARY, "r", encoding="utf-8-sig") as dfh:
                txt = dfh.read().strip()
            if txt:
                seeded.append(
                    {
                        "id": "surfcore_seed_diary",
                        "date": "2026-11-07",
                        "title": "从旧家带过来的小日记",
                        "content": txt[:800],
                        "created_at": "2026-11-07 23:00",
                    }
                )
        except Exception:
            pass
    try:
        os.makedirs(os.path.dirname(DIARY_PATH), exist_ok=True)
        bot_env.atomic_write_text(DIARY_PATH, json.dumps(seeded, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass
    return seeded


def _save_diaries(items: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(DIARY_PATH), exist_ok=True)
    bot_env.atomic_write_text(DIARY_PATH, json.dumps(items[:60], ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Group Slang / In-Joke Dictionary
# ---------------------------------------------------------------------------

def load_slang() -> List[Dict[str, Any]]:
    try:
        with open(SLANG_PATH, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict) and x.get("term")]
    except Exception:
        pass
    init: List[Dict[str, Any]] = []
    try:
        os.makedirs(os.path.dirname(SLANG_PATH), exist_ok=True)
        bot_env.atomic_write_text(SLANG_PATH, json.dumps(init, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass
    return init


def add_slang(term: str, meaning: str, usage: str = "") -> Dict[str, Any]:
    t = str(term or "").strip()[:40]
    m = str(meaning or "").strip()[:200]
    u = str(usage or "").strip()[:120]
    if not t or not m:
        raise ValueError("词条和含义都不能为空")
    with file_lock(COMPANION_LOCK_PATH):
        items = load_slang()
        for it in items:
            if str(it.get("term") or "").strip().lower() == t.lower():
                it["meaning"] = m
                if u:
                    it["usage"] = u
                it["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d")
                bot_env.atomic_write_text(SLANG_PATH, json.dumps(items, ensure_ascii=False, indent=2) + "\n")
                return it
        entry = {
            "id": f"sl_{uuid.uuid4().hex[:10]}",
            "term": t,
            "meaning": m,
            "usage": u,
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d"),
        }
        items.insert(0, entry)
        bot_env.atomic_write_text(SLANG_PATH, json.dumps(items[:200], ensure_ascii=False, indent=2) + "\n")
        return entry


def delete_slang(slang_id: str) -> bool:
    sid = str(slang_id or "").strip()
    if not sid:
        return False
    with file_lock(COMPANION_LOCK_PATH):
        items = load_slang()
        kept = [it for it in items if str(it.get("id") or "") != sid]
        if len(kept) == len(items):
            return False
        bot_env.atomic_write_text(SLANG_PATH, json.dumps(kept, ensure_ascii=False, indent=2) + "\n")
        return True


def match_slang_for_text(text: str, limit: int = 4) -> List[Dict[str, Any]]:
    if not text:
        return []
    low = text.lower()
    hits = []
    for it in load_slang():
        term = str(it.get("term") or "").strip()
        if term and term.lower() in low:
            hits.append(it)
            if len(hits) >= limit:
                break
    return hits


def is_natural_closure_message(text: str) -> Optional[str]:
    """Detect pure ack / goodbye messages with no open question (ported from SurfCore)."""
    s = str(text or "").strip()
    if not s or len(s) > 22:
        return None
    if _OPEN_QUESTION_RE.search(s):
        return None
    if _END_STRONG_RE.match(s):
        return "道别/结束语"
    if _ACK_ONLY_RE.match(s):
        return "纯附和/应答"
    return None


# ---------------------------------------------------------------------------
# LLM Generation Helpers (ultra-cheap gemini-3.5-flash-lite, ZERO periods!)
# ---------------------------------------------------------------------------

def _get_admin_qq_list() -> List[str]:
    raw = os.environ.get("ADMIN_QQ_IDS", "")
    return [x.strip() for x in raw.split(",") if x.strip().isdigit()]


def _send_admin_dm(napcat_call: Callable[..., Any], text: str) -> bool:
    targets = _get_admin_qq_list()
    if not targets or not text:
        return False
    ok_any = False
    for uid in targets:
        try:
            ok, _, _ = napcat_call("/send_private_msg", {"user_id": int(uid), "message": text}, timeout=6.0)
            if ok:
                ok_any = True
        except Exception:
            pass
    return ok_any


def _gen_deko_text(prompt: str, source: str = "companion") -> str:
    res = gemini_api_client.generate_content(
        [{"role": "user", "parts": [{"text": prompt}]}],
        model="gemini-3.5-flash-lite",
        fallback_model="gemini-3.8-flash",
        thought_level="low",
        enable_web_search=False,
        temperature=0.75,
        timeout=25.0,
    )
    try:
        import token_usage
        usage = res.get("usage") or {}
        if res.get("ok") and usage:
            token_usage.record_usage(
                usage,
                session_key="system:companion",
                source=source,
                model=str(res.get("model") or "gemini-3.5-flash-lite"),
                duration_ms=int(res.get("duration_ms") or 0),
                response_len=len(str(res.get("text") or "")),
            )
    except Exception:
        pass
    if not res.get("ok"):
        return ""
    raw = str(res.get("text") or "").strip().strip('"').strip("'")
    return _strip_periods(raw)


def _record_outreach(kind: str, text: str, ok: bool) -> None:
    with file_lock(COMPANION_LOCK_PATH):
        st = load_state()
        hist = st.get("history") if isinstance(st.get("history"), list) else []
        hist.insert(
            0,
            {
                "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "kind": kind,
                "ok": bool(ok),
                "text": text[:200],
            },
        )
        st["history"] = hist[:40]
        _save_state(st)


# ---------------------------------------------------------------------------
# Concrete Companion Actions (Manual & Scheduled)
# ---------------------------------------------------------------------------

def send_morning_greeting(napcat_call: Callable[..., Any], catch_up: bool = False) -> Dict[str, Any]:
    theme = random.choice(MORNING_THEMES)
    now_hm = datetime.datetime.now().strftime("%H:%M")
    bot_name = _bot_display_name()
    prompt = (
        f"你是 {bot_name}（17岁紫发轻度傲娇哈基米猫娘，最喜欢主人）。现在是 {now_hm}，"
        f"{'稍微晚了一点点，' if catch_up else ''}请主动私聊给主人发一句早安问候。\n"
        f"可以自然顺带提一下「{theme}」这个小话题。\n"
        "严格要求：1~2句、20~55字、自然亲切带点撒娇感，句尾自然带1个喵或喵~；"
        "绝对禁用中文句号「。」、禁用emoji、禁用Markdown、不写括号动作、不提定时任务；只输出要发给主人的话。"
    )
    text = _gen_deko_text(prompt, source="greeting") or "早安主人~睡醒了没呀，今天也要元气满满喵~"
    ok = _send_admin_dm(napcat_call, text)
    if ok:
        with file_lock(COMPANION_LOCK_PATH):
            st = load_state()
            st["last_morning_date"] = datetime.datetime.now().strftime("%Y-%m-%d")
            _save_state(st)
    _record_outreach("早安问候", text, ok)
    return {"ok": ok, "text": text, "theme": theme}


def send_night_greeting(napcat_call: Callable[..., Any]) -> Dict[str, Any]:
    theme = random.choice(NIGHT_THEMES)
    bot_name = _bot_display_name()
    prompt = (
        f"你是 {bot_name}（17岁紫发轻度傲娇哈基米猫娘，最喜欢主人）。现在夜深了，请主动私聊给主人道一句晚安。\n"
        f"可以顺带轻轻叮嘱一句「{theme}」。\n"
        "严格要求：1~2句、20~55字、自然温柔带点傲娇撒娇，句尾带1个喵或喵~；"
        "绝对禁用中文句号「。」、禁用emoji、禁用Markdown、不写括号动作；只输出要发给主人的话。"
    )
    text = _gen_deko_text(prompt, source="greeting") or "主人这么晚了该睡啦，别熬夜打游戏了，晚安喵~"
    ok = _send_admin_dm(napcat_call, text)
    if ok:
        with file_lock(COMPANION_LOCK_PATH):
            st = load_state()
            st["last_night_date"] = datetime.datetime.now().strftime("%Y-%m-%d")
            _save_state(st)
    _record_outreach("晚安问候", text, ok)
    return {"ok": ok, "text": text, "theme": theme}


def send_owner_proactive_share(napcat_call: Callable[..., Any]) -> Dict[str, Any]:
    """Proactively DM the owner with a fresh Bilibili video find or warm check-in."""
    bot_name = _bot_display_name()
    mem = bili_surf.load_memory()
    items = [
        it for it in (mem.get("items") or [])
        if isinstance(it, dict) and it.get("bvid") and not it.get("owner_shared_at")
    ]
    items.sort(key=lambda x: (-int(x.get("score") or 0), -int(x.get("watched_ts") or 0)))

    chosen_video = items[0] if items else None
    if chosen_video:
        prompt = (
            f"你是 {bot_name}（17岁紫发轻度傲娇哈基米猫娘，最喜欢主人）。你刚逛 B 站刷到一个挺合胃口的视频，忍不住想私聊分享给主人看看！\n"
            f"视频标题：{chosen_video['title']}\n"
            f"UP主：{chosen_video.get('owner') or '未知'}\n"
            f"你的感想参考：{chosen_video.get('note') or ''}\n"
            "严格要求：写 1~2 句自然可爱的分享语（30~65字），像真猫娘凑过来给主人递手机看，不要复述完整标题也不要写链接（系统会自动附在后面），句尾自然带1个喵或喵~；"
            "绝对禁用中文句号「。」、禁用emoji、禁用Markdown、不写括号动作；只输出这段话。"
        )
        blurb = _gen_deko_text(prompt, source="owner_share") or "主人快看我刚在B站刷到个挺有意思的视频，感觉你会喜欢喵~"
        full_msg = f"{blurb}\n{chosen_video['title']}\n{chosen_video['url']}"
        ok = _send_admin_dm(napcat_call, full_msg)
        if ok:
            with file_lock(bili_surf.BILI_LOCK_PATH):
                m2 = bili_surf.load_memory()
                for it in (m2.get("items") or []):
                    if it.get("bvid") == chosen_video["bvid"]:
                        it["owner_shared_at"] = int(time.time())
                        break
                bili_surf._save_memory(m2)
    else:
        prompt = (
            f"你是 {bot_name}（17岁紫发轻度傲娇哈基米猫娘，最喜欢主人）。现在空闲了一会儿，你有点惦记主人，主动发一条简短自然的私聊搭话/问候（比如问问在忙啥、打游戏赢没赢、喝水了没）。\n"
            "严格要求：1~2句、18~48字，自然随口带点轻度傲娇和撒娇，句尾带1个喵或喵~；"
            "绝对禁用中文句号「。」、禁用emoji、禁用Markdown、不写括号动作；只输出要发的话。"
        )
        full_msg = _gen_deko_text(prompt, source="owner_share") or "主人在干嘛呢，摸鱼半天没见你冒泡，过来戳你一下喵~"
        ok = _send_admin_dm(napcat_call, full_msg)

    if ok:
        today_key = datetime.datetime.now().strftime("%Y-%m-%d")
        with file_lock(COMPANION_LOCK_PATH):
            st = load_state()
            if st.get("owner_share_date") != today_key:
                st["owner_share_date"] = today_key
                st["owner_share_count_today"] = 1
            else:
                st["owner_share_count_today"] = int(st.get("owner_share_count_today") or 0) + 1
            st["last_owner_share_ts"] = int(time.time())
            _save_state(st)
    _record_outreach("主动分享" if chosen_video else "主动惦记", full_msg, ok)
    return {"ok": ok, "text": full_msg, "has_video": bool(chosen_video)}


def write_daily_diary(napcat_call: Optional[Callable[..., Any]] = None, push_dm: Optional[bool] = None) -> Dict[str, Any]:
    """Write a short evening diary based on today's Bilibili finds & chat activity."""
    cfg = load_config()
    bot_name = _bot_display_name()
    today_key = datetime.datetime.now().strftime("%Y-%m-%d")
    mem = bili_surf.load_memory()
    recent_vids = [
        f"《{it.get('title', '')[:36]}》({it.get('note', '')[:45]})"
        for it in (mem.get("items") or [])[:4]
    ]
    vid_ctx = "；".join(recent_vids) if recent_vids else "今天主要在群里看大家聊天摸鱼"

    prompt = (
        f"你是 {bot_name}（17岁紫发傲娇哈基米猫娘），今天是 {today_key}，睡前写一篇短短的私人小日记。\n"
        f"今天你在 B 站刷到的素材：{vid_ctx}\n"
        "请用第一人称写 80~140 字的小日记，自然可爱、有一点小心思（比如惦记主人、吐槽群友或今天刷到的视频），"
        "绝对禁用中文句号「。」、禁用emoji、禁用Markdown标题符号；直接输出日记正文。"
    )
    content = _gen_deko_text(prompt, source="diary")
    if not content:
        return {"ok": False, "error": "日记生成失败"}

    entry = {
        "id": f"diary_{today_key}_{uuid.uuid4().hex[:6]}",
        "date": today_key,
        "title": f"{today_key} 睡前小日记",
        "content": content,
        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    with file_lock(COMPANION_LOCK_PATH):
        items = load_diaries()
        items.insert(0, entry)
        _save_diaries(items)
        st = load_state()
        st["last_diary_date"] = today_key
        _save_state(st)

    should_push = cfg["diary_push_dm"] if push_dm is None else bool(push_dm)
    pushed = False
    if should_push and napcat_call is not None:
        pushed = _send_admin_dm(napcat_call, f"📔 {entry['title']}\n{content}")
    _record_outreach("每日小日记", content, True)
    return {"ok": True, "entry": entry, "pushed_dm": pushed}


# ---------------------------------------------------------------------------
# Background Scheduler Tick (called every 60s from onebot-ws-guard.py)
# ---------------------------------------------------------------------------

def check_and_run_scheduled_tasks(napcat_call: Callable[..., Any]) -> Dict[str, Any]:
    try:
        import bot_plugins
        companion_on = bool(bot_plugins.is_enabled("owner_companion"))
        bili_on = bool(bot_plugins.is_enabled("bili_surf"))
    except Exception:
        companion_on = True
        bili_on = True
    if not companion_on and not bili_on:
        return {"actions": []}

    cfg = load_config()
    st = load_state()
    now = time.time()
    dt = datetime.datetime.fromtimestamp(now)
    today_key = dt.strftime("%Y-%m-%d")
    cur_mins = dt.hour * 60 + dt.minute
    actions: List[str] = []

    if companion_on:
        # 1. Morning greeting (with configurable catch-up grace hours)
        if cfg["morning_enabled"] and st.get("last_morning_date") != today_key:
            m_mins = _hhmm_to_mins(cfg["morning_time"])
            grace = int(cfg["morning_grace_hours"]) * 60
            if m_mins <= cur_mins <= m_mins + grace:
                r = send_morning_greeting(napcat_call, catch_up=(cur_mins - m_mins > 15))
                if r.get("ok"):
                    actions.append("morning_greeting")

        # 2. Night greeting (within 30 min window)
        if cfg["night_enabled"] and st.get("last_night_date") != today_key:
            n_mins = _hhmm_to_mins(cfg["night_time"])
            if n_mins <= cur_mins <= n_mins + 30:
                r = send_night_greeting(napcat_call)
                if r.get("ok"):
                    actions.append("night_greeting")

        # 3. Daily diary (within 40 min window)
        if cfg["diary_enabled"] and st.get("last_diary_date") != today_key:
            d_mins = _hhmm_to_mins(cfg["diary_time"])
            if d_mins <= cur_mins <= d_mins + 40:
                r = write_daily_diary(napcat_call)
                if r.get("ok"):
                    actions.append("daily_diary")

        # 4. Proactive Owner Sharing (outside quiet hours, avoiding ±90m around morning/night greetings, with natural jitter)
        if (
            cfg["owner_share_enabled"]
            and cfg["owner_share_daily_max"] > 0
            and not _in_quiet_hours(dt, cfg["quiet_start"], cfg["quiet_end"])
        ):
            m_mins = _hhmm_to_mins(cfg["morning_time"])
            n_mins = _hhmm_to_mins(cfg["night_time"])
            near_greeting = (
                (cfg["morning_enabled"] and abs(cur_mins - m_mins) < 90)
                or (cfg["night_enabled"] and min(abs(cur_mins - n_mins), 1440 - abs(cur_mins - n_mins)) < 90)
            )
            st = load_state()
            cnt = int(st.get("owner_share_count_today") or 0) if st.get("owner_share_date") == today_key else 0
            last_share_ts = float(st.get("last_owner_share_ts") or 0.0)
            gap_ok = (now - last_share_ts) >= float(cfg["owner_share_min_gap_hours"]) * 3600.0
            if (
                not near_greeting
                and cnt < cfg["owner_share_daily_max"]
                and gap_ok
                and dt.hour >= 11
                and random.random() < 0.04
            ):
                r = send_owner_proactive_share(napcat_call)
                if r.get("ok"):
                    actions.append("owner_share")

    # 5. Bilibili auto-reply to received inbox comments & auto-comment on watched videos (requires bili_surf enabled)
    if bili_on and not _in_quiet_hours(dt, cfg["quiet_start"], cfg["quiet_end"]) and 9 <= dt.hour <= 23:
        cap = int(cfg.get("bili_comment_daily_max", 3))
        cd_mins = int(cfg.get("bili_comment_cooldown_mins", 60))
        if cfg.get("bili_auto_reply_inbox"):
            r = bili_surf.auto_reply_pending_inbox(daily_cap=cap, cooldown_mins=max(15, cd_mins // 2))
            if r.get("ok"):
                actions.append("bili_auto_reply")
                if cfg.get("bili_comment_notify_dm", False):
                    _send_admin_dm(
                        napcat_call,
                        f"💬 我在 B 站回复了 @{r.get('target_user', '网友')}（《{r.get('title', '')[:28]}》）：\n"
                        f"「{r.get('content', '')}」\n直达：{r.get('url', '')}",
                    )
        if cfg.get("bili_auto_comment_videos"):
            r = bili_surf.auto_comment_best_watched_video(
                daily_cap=cap,
                cooldown_mins=cd_mins,
                min_score=int(cfg.get("bili_comment_min_score", 16)),
            )
            if r.get("ok"):
                actions.append("bili_auto_comment")
                if cfg.get("bili_comment_notify_dm", False):
                    _send_admin_dm(
                        napcat_call,
                        f"📝 我在 B 站视频《{r.get('title', '')[:30]}》下发了条评论：\n"
                        f"「{r.get('content', '')}」\n直达：{r.get('url', '')}",
                    )

    return {"actions": actions}
